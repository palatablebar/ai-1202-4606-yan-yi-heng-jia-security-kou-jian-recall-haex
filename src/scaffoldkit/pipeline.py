"""演艺桁架安全扣件召回主业务编排管道：串联 7 个独立子包并维护四维版本同步。"""

from __future__ import annotations

import threading
from dataclasses import replace as scf_dataclass_replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from scaffoldkit.db_store import StageRigLedger
from scaffoldkit.rigging_parser.service import TrussKitLexiconService
from scaffoldkit.truss_registry.service import TrussKitCatalogConflictError, TrussKitCatalogService
from scaffoldkit.load_interlock.service import TrussKitRestrictionService
from scaffoldkit.kit_candidates.service import TrussKitRecallService
from scaffoldkit.kit_candidates.contracts import TrussKitRecallResult
from scaffoldkit.fatigue_metrics.service import TrussKitTelemetryService
from scaffoldkit.bundle_ranker.service import TrussKitRankerService
from scaffoldkit.dispatch_allocation.allocator import (
    scf_coerce_floor,
    scf_extract_load_floor,
    scf_extract_required_count,
)
from scaffoldkit.dispatch_allocation.service import TrussKitDispatchService
from scaffoldkit.handover_log.service import TrussKitAuditService, TrussKitStaleReceiptError

#: 询单对象中承载下限字段的兼容键名（中英文/不同命名风格）。
_SCF_INQUIRY_FLOOR_KEYS = (
    "min_load_kn",
    "load_floor_kn",
    "load_floor",
    "floor",
    "carry_floor_kn",
    "carry_floor",
    "carry_lower_bound_kn",
    "required_load_kn",
    "min_safe_load_kn",
    "load_lower_bound_kn",
    "load_lower_bound",
    "min_load",
    "承载下限",
    "荷载下限",
    "承载下限_kn",
    "询单承载下限",
)
#: 询单对象中需求件数字段的兼容键名。
_SCF_INQUIRY_COUNT_KEYS = (
    "required_count",
    "demand_count",
    "need_count",
    "target_count",
    "spare_count",
    "required_quantity",
    "quantity",
    "count",
    "need",
    "demand",
    "required_quantity_count",
    "需求数量",
    "件数",
)


def scf_resolve_inquiry_floor(
    min_load_kn: Any = None,
    inquiry: Optional[Mapping[str, Any]] = None,
    query_text: str = "",
) -> Optional[float]:
    """按 显式参数 > 询单对象 > 询单文本抽取 的优先级解析承载下限（kN）。"""
    if min_load_kn is not None and str(min_load_kn).strip() != "":
        return scf_coerce_floor(min_load_kn)
    if inquiry:
        for scf_key in _SCF_INQUIRY_FLOOR_KEYS:
            if scf_key in inquiry and inquiry[scf_key] is not None and str(inquiry[scf_key]).strip() != "":
                return scf_coerce_floor(inquiry[scf_key])
    return scf_extract_load_floor(query_text) if query_text else None


def scf_resolve_inquiry_count(
    required_count: Any = None,
    inquiry: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """解析询单需求件数；无法解析时返回 None（由编排层回退到 limit）。"""
    scf_raw: Any = required_count
    if scf_raw is None and inquiry:
        for scf_key in _SCF_INQUIRY_COUNT_KEYS:
            if scf_key in inquiry and inquiry[scf_key] is not None and str(inquiry[scf_key]).strip() != "":
                scf_raw = inquiry[scf_key]
                break
    if scf_raw is None or str(scf_raw).strip() == "":
        return None
    scf_count = int(scf_raw)
    if scf_count <= 0:
        raise ValueError("SCF_INVALID_REQUIRED_COUNT")
    return scf_count


class KitDispatchPipeline:
    """负责演艺桁架安全扣件召回的在线检索、暂存发布、回滚、禁售更新与回执核验。"""

    def __init__(self, store: StageRigLedger) -> None:
        self.scf_store = store
        self.scf_lock = threading.RLock()
        conn = store.connection
        self.scf_lexicon = TrussKitLexiconService(conn)
        self.scf_catalog = TrussKitCatalogService(conn)
        self.scf_restriction = TrussKitRestrictionService(conn)
        self.scf_recall = TrussKitRecallService()
        self.scf_telemetry = TrussKitTelemetryService(conn)
        self.scf_ranker = TrussKitRankerService(conn)
        self.scf_dispatch = TrussKitDispatchService(conn)
        self.scf_audit = TrussKitAuditService(conn)

    def read_scf_status(self) -> Dict[str, Any]:
        """汇总数据库模式、表记录数、四维世代与熔断状态。"""
        with self.scf_lock:
            editions = self.scf_audit.read_scf_editions()
            return {
                "service": "scaffoldkit",
                "title": "演艺桁架安全扣件召回",
                "mode": "fulfillment",
                "db_path": str(self.scf_store.scf_db_path),
                "journal_mode": self.scf_store.read_scf_journal_mode(),
                "editions": editions.serialize_scf_editions(),
                "active_schema": self.scf_telemetry.active_scf_schema(),
                "breaker_tripped": self.scf_ranker.is_scf_breaker_tripped(),
                "counts": self.scf_store.fetch_scf_counts(),
            }

    def execute_scf_query(
        self,
        query_text: str,
        at: str = "2026-12-02T10:00:00Z",
        zone: str = "",
        limit: int = 5,
        user_id: Optional[str] = None,
        subject_id: str = "",
        layer: str = "",
        history: Optional[Sequence[str]] = None,
        export_receipt_path: Optional[Path] = None,
        min_load_kn: Any = None,
        required_count: Any = None,
        fallback_credibility: float = 0.5,
        decay_half_life_h: float = 24.0,
        inquiry: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """执行从词典解析、禁售过滤、双路召回、双时点遥测到重排与回执签发的完整链路。

        新增询单承载下限（``min_load_kn``，kN）与需求件数（``required_count``）：
        解析出下限后，实测低于下限的件由安全门控在排序前从召回池剔除，随后生成
        带失联补位判断与逐项依据的 ``dispatch_list`` 调拨清单。
        """
        with self.scf_lock:
            scf_floor_kn = scf_resolve_inquiry_floor(min_load_kn, inquiry, query_text)
            scf_required_n = scf_resolve_inquiry_count(required_count, inquiry)
            if scf_required_n is None:
                scf_required_n = scf_extract_required_count(query_text)
            scf_demand_n = scf_required_n if scf_required_n is not None else int(limit)
            parsed = self.scf_lexicon.parse_scf_request(
                query_text,
                at,
                history,
            )
            items = self.scf_catalog.list_scf_items()
            cat_gen = self.scf_catalog.current_scf_cat_gen()
            visibility = self.scf_restriction.evaluate_scf_items(
                items,
                at,
                user_id,
            )
            recall_res = self.scf_recall.retrieve_scf_candidates(
                parsed,
                items,
                visibility,
                zone,
            )
            # 标准化参照池只含当前可见/在租件：已禁租件的极端补报不得拉偏在用件 z 分。
            bundle = self.scf_telemetry.resolve_scf_bundle(
                items,
                at,
                scf_reference_ids=tuple(visibility.scf_visible_ids),
                scf_decay_half_life_h=float(decay_half_life_h),
                scf_fallback_credibility=float(fallback_credibility),
            )
            dispatch = self.scf_dispatch.build_scf_dispatch_list(
                query_text=query_text,
                evaluated_at=at,
                recall_result=recall_res,
                rig_packs=items,
                signal_bundle=bundle,
                visibility=visibility,
                min_load_kn=scf_floor_kn,
                required_count=scf_demand_n,
                limit=int(limit),
                fallback_credibility=float(fallback_credibility),
                decay_half_life_h=float(decay_half_life_h),
            )
            # 承载下限门控结果回灌召回池：被剔除件不再进入重排与回执 item_ids。
            scf_rank_recall = recall_res
            if scf_floor_kn is not None:
                scf_eligible_set = set(dispatch.scf_eligible_ids)
                scf_gated_hits = tuple(h for h in recall_res.scf_hits if h.kit_id in scf_eligible_set)
                scf_gate_trace = tuple(
                    f"scf:load_floor_gate:{ex.reason_code}:{ex.kit_id}" for ex in dispatch.scf_excluded
                )
                if scf_gated_hits:
                    scf_rank_recall = scf_dataclass_replace(
                        recall_res,
                        scf_hits=scf_gated_hits,
                        scf_trace=tuple(recall_res.scf_trace) + scf_gate_trace + ("scf:load_floor_gate_applied",),
                    )
                elif not recall_res.scf_hits:
                    # 原本就是零相关召回（如脏查询/零结果演练），保留原状态与放宽轨迹。
                    scf_rank_recall = recall_res
                else:
                    scf_rank_recall = TrussKitRecallResult(
                        scf_status="SCF_NO_KIT_MEETS_LOAD_FLOOR",
                        scf_tier_used=recall_res.scf_tier_used,
                        scf_trace=tuple(recall_res.scf_trace)
                        + scf_gate_trace
                        + ("scf:load_floor_gate_empty_pool",),
                        scf_hits=(),
                    )
            plan = self.scf_ranker.rank_scf_candidates(
                scf_rank_recall,
                items,
                bundle,
                limit,
                subject_id,
                layer,
                at,
            )
            slip = self.scf_audit.issue_scf_receipt(
                parsed,
                visibility,
                plan,
                cat_gen,
                bundle.scf_tel_gen,
                at,
                export_receipt_path,
            )
            plan_data = plan.serialize_scf_plan()
            dispatch_data = dispatch.serialize_scf_dispatch()
            return {
                "service": "scaffoldkit",
                "evaluated_at": at,
                "outcome_code": plan_data["outcome_code"],
                "load_floor_kn": scf_floor_kn,
                "required_count": scf_demand_n,
                "approved_kits": plan_data["approved_kits"],
                "quota_allocation": plan_data["quota_allocation"],
                "experiment_arm": plan_data["experiment_arm"],
                "breaker_tripped": plan_data["breaker_tripped"],
                "breaker_reason": plan_data["breaker_reason"],
                "grounded_answer": plan_data["grounded_answer"],
                "dispatch_list": dispatch_data,
                "dispatch": dispatch_data,
                "allocation_list": dispatch_data,
                "allocation": dispatch_data,
                "transfer_list": dispatch_data,
                "transfer": dispatch_data,
                "query_analysis": parsed.serialize_scf_query(),
                "visibility": visibility.serialize_scf_visibility(),
                "recall": scf_rank_recall.serialize_scf_recall(),
                "telemetry": bundle.serialize_scf_bundle(),
                "receipt": slip.serialize_scf_receipt(),
            }

    def build_scf_dispatch_only(
        self,
        query_text: str,
        at: str = "2026-12-02T10:00:00Z",
        zone: str = "",
        limit: int = 5,
        user_id: Optional[str] = None,
        min_load_kn: Any = None,
        required_count: Any = None,
        inquiry: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """调拨清单专用入口：复用召回链路但只返回清单与门控/依据摘要。"""
        result = self.execute_scf_query(
            query_text=query_text,
            at=at,
            zone=zone,
            limit=limit,
            user_id=user_id,
            min_load_kn=min_load_kn,
            required_count=required_count,
            inquiry=inquiry,
        )
        return {
            "service": "scaffoldkit",
            "evaluated_at": at,
            "query_text": query_text,
            "zone": zone,
            "dispatch_list": result["dispatch_list"],
            "receipt_id": result["receipt"]["receipt_id"],
            "outcome_code": result["outcome_code"],
        }

    def upsert_scf_lexicon_rule(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.scf_lock:
            return self.scf_lexicon.upsert_scf_rule(payload, at)

    def list_scf_lexicon_rules(self) -> List[Dict[str, Any]]:
        with self.scf_lock:
            return [r.serialize_scf_rule() for r in self.scf_lexicon.list_scf_rules()]

    def stage_scf_catalog_batch(
        self,
        batch_id: str,
        rows: Sequence[Dict[str, Any]],
        at: str,
    ) -> Dict[str, Any]:
        with self.scf_lock:
            summary = self.scf_catalog.stage_scf_batch(batch_id, rows, at)
            return summary.serialize_scf_stage()

    def publish_scf_catalog_batch(
        self,
        batch_id: str,
        expected_generation: int,
        at: str,
    ) -> Dict[str, Any]:
        with self.scf_lock:
            edition = self.scf_catalog.publish_scf_batch(batch_id, expected_generation, at)
            return edition.serialize_scf_edition()

    def restore_scf_catalog_generation(
        self,
        target_generation: int,
        expected_generation: int,
        at: str,
    ) -> Dict[str, Any]:
        with self.scf_lock:
            edition = self.scf_catalog.restore_scf_generation(target_generation, expected_generation, at)
            return edition.serialize_scf_edition()

    def list_scf_catalog_items(self) -> List[Dict[str, Any]]:
        with self.scf_lock:
            return [it.serialize_scf_item() for it in self.scf_catalog.list_scf_items()]

    def set_scf_restriction(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.scf_lock:
            return self.scf_restriction.set_scf_restriction(payload, at)

    def upsert_scf_grant(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.scf_lock:
            return self.scf_restriction.upsert_scf_grant(payload, at)

    def ingest_scf_telemetry(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.scf_lock:
            return self.scf_telemetry.ingest_scf_point(payload, at)

    def trip_scf_breaker(self, reason: str, at: str) -> Dict[str, Any]:
        with self.scf_lock:
            return self.scf_ranker.trip_scf_breaker(reason, at)

    def reset_scf_breaker(self, at: str) -> Dict[str, Any]:
        with self.scf_lock:
            return self.scf_ranker.reset_scf_breaker(at)

    def verify_scf_receipt(self, receipt_id: str) -> Dict[str, Any]:
        with self.scf_lock:
            chk = self.scf_audit.verify_scf_receipt(receipt_id)
            return chk.serialize_scf_check()

    def submit_scf_feedback(self, receipt_id: str, note: str, at: str) -> Dict[str, Any]:
        with self.scf_lock:
            return self.scf_audit.submit_scf_feedback(receipt_id, note, at)


TrussKitPipelineConflictError = TrussKitCatalogConflictError
TrussKitPipelineStaleReceiptError = TrussKitStaleReceiptError
