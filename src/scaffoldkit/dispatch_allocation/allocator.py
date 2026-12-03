"""调拨清单纯逻辑：承载下限解析、安全门控、可信度折减与实测优先的补位编排。

本模块不依赖数据库与 HTTP，所有输入均为既有召回/遥测/可见性契约对象，便于
单元测试与在管道外复用。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scaffoldkit.bundle_ranker.rig_selector import scf_score_components
from scaffoldkit.dispatch_allocation.contracts import (
    SCF_DISPATCH_EMPTY,
    SCF_DISPATCH_FULFILLED_MEASURED,
    SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES,
    SCF_DISPATCH_NO_FLOOR,
    SCF_DISPATCH_PARTIAL_SHORTFALL,
    SCF_GATE_MEASURED_BELOW_FLOOR,
    SCF_GATE_NOMINAL_BELOW_FLOOR,
    SCF_GATE_NOT_VISIBLE,
    SCF_ROLE_LOST_CONTACT_SUBSTITUTE,
    SCF_ROLE_MEASURED_PRIMARY,
    TrussKitDispatchExclusion,
    TrussKitDispatchItem,
    TrussKitDispatchList,
)
from scaffoldkit.fatigue_metrics.contracts import TrussKitResolvedSignal
from scaffoldkit.fatigue_metrics.cycle_sensor import (
    SCF_NOMINAL_FALLBACK_CREDIBILITY,
    SCF_READING_DECAY_HALF_LIFE_H,
    SCF_CONTACT_LOST,
    SCF_CONTACT_MEASURED,
    scf_credibility_factor,
)
from scaffoldkit.kit_candidates.contracts import TrussKitRecallHit
from scaffoldkit.truss_registry.contracts import TrussKitCatalogItem

#: 荷载下限上下文中的数值+单位（中文/英文/符号）。单位缺省按主基准 kN 处理。
_SCF_FLOOR_CN_RE = re.compile(
    r"(?:承载(?:力|荷载|负荷|安全)?|荷载|负荷|承重|安全荷载)?\s*"
    r"(?:承载下限|荷载下限|承重下限|负荷下限|下限|底线|门槛|最低承载|最低荷载|"
    r"最低承重|最低负荷|不低于|不少于|不得低于|不能低于|≥|>=|＞=)\s*"
    r"[:：为是]?\s*([0-9]+(?:\.[0-9]+)?)\s*"
    r"(kN|KN|kn|K N|千牛|N|n)?",
)
_SCF_FLOOR_EN_RE = re.compile(
    r"(?:min(?:imum)?[ _-]?(?:load|capacity|safe[ _-]?load|rating)?|"
    r"at[ _-]?least|lower[ _-]?bound(?:[ _-]?of[ _-]?load)?)\s*"
    r"[:=]?\s*([0-9]+(?:\.[0-9]+)?)\s*(kN|KN|kn|N|n)?",
    re.IGNORECASE,
)
_SCF_NUMBER_UNIT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(kN|KN|kn|千牛|N|n)\b")
_SCF_COUNT_RE = re.compile(
    r"(?:需求(?:数量|件数)?|需要|需|要|凑齐|配齐|调拨(?:数量|件数)?|备件(?:数量|件数)?)\s*"
    r"[:：]?\s*([0-9]{1,4})\s*(?:件|套|个|根|条|组)?"
    r"|([0-9]{1,4})\s*(?:件|套|个|根|条|组)(?:扣件|成套包|备件|卡扣|夹具)?"
)


def scf_normalize_inquiry_text(scf_text: str) -> str:
    """NFKC 归一化询单文本（全角数字/字母/符号转半角），不改变业务语义。"""
    return unicodedata.normalize("NFKC", str(scf_text or ""))


def scf_convert_floor_value(scf_number: str, scf_unit: Optional[str]) -> float:
    """把询单中的下限数值归一到主基准单位 kN（N 按 0.001 换算）。"""
    scf_val = float(scf_number)
    scf_u = (scf_unit or "kN").strip()
    if scf_u in ("N", "n"):
        return round(scf_val * 0.001, 6)
    return round(scf_val, 6)


def scf_extract_load_floor(scf_query_text: str) -> Optional[float]:
    """从询单自由文本中解析承载下限（kN）。

    只接受下限语境关键词锚定的数值，避免把规格里的 ``50mm`` / ``10kN`` 误判为
    下限；显式传入的 ``min_load_kn`` 优先级高于本解析结果。
    """
    scf_norm = scf_normalize_inquiry_text(scf_query_text)
    for scf_re in (_SCF_FLOOR_CN_RE, _SCF_FLOOR_EN_RE):
        scf_m = scf_re.search(scf_norm)
        if scf_m:
            scf_unit = scf_m.group(2) if scf_m.lastindex and scf_m.lastindex >= 2 else None
            try:
                return scf_convert_floor_value(scf_m.group(1), scf_unit)
            except (ValueError, TypeError):
                continue
    return None


def scf_extract_required_count(scf_query_text: str) -> Optional[int]:
    """从询单自由文本中解析需求件数（如“需2套”“需求 3 件”）；缺省返回 None。"""
    scf_norm = scf_normalize_inquiry_text(scf_query_text)
    scf_m = _SCF_COUNT_RE.search(scf_norm)
    if not scf_m:
        return None
    scf_raw = scf_m.group(1) or scf_m.group(2)
    try:
        scf_count = int(scf_raw)
    except (TypeError, ValueError):
        return None
    return scf_count if scf_count > 0 else None


def scf_coerce_floor(scf_value: Any) -> Optional[float]:
    """把 CLI/HTTP/询单对象中的下限参数宽松归一为 float kN；空值返回 None。"""
    if scf_value is None:
        return None
    if isinstance(scf_value, bool):
        raise ValueError("SCF_INVALID_LOAD_FLOOR")
    if isinstance(scf_value, (int, float)):
        scf_floor = float(scf_value)
    else:
        scf_txt = str(scf_value).strip()
        if not scf_txt:
            return None
        scf_m = _SCF_NUMBER_UNIT_RE.search(scf_txt)
        if scf_m:
            scf_floor = scf_convert_floor_value(scf_m.group(1), scf_m.group(2))
        else:
            scf_floor = float(re.sub(r"[^0-9.\-]", "", scf_txt) or "0")
    if scf_floor < 0:
        raise ValueError("SCF_INVALID_LOAD_FLOOR")
    return round(scf_floor, 6)


@dataclass(frozen=True)
class _ScfDispatchCandidate:
    hit: TrussKitRecallHit
    pack: TrussKitCatalogItem
    sig: TrussKitResolvedSignal
    load_value: float
    load_source: str
    contact_state: str
    confidence: float
    source_credibility: float
    priority_score: float
    floor_margin: Optional[float]
    reasons: Tuple[str, ...]
    basis: str
    evidence: Dict[str, Any]


def _scf_contact_of(sig: TrussKitResolvedSignal) -> str:
    if sig.scf_contact_state in (SCF_CONTACT_MEASURED, SCF_CONTACT_LOST):
        return sig.scf_contact_state
    return SCF_CONTACT_MEASURED if sig.scf_src_kind == "telemetry_live" else SCF_CONTACT_LOST


def _scf_fmt_hours(scf_hours: float) -> str:
    return f"{scf_hours:.1f}h"


def _scf_build_candidate_basis(
    *,
    at: str,
    sig: TrussKitResolvedSignal,
    contact: str,
    confidence: float,
    source_cred: float,
    priority: float,
    floor: Optional[float],
    margin: Optional[float],
    ignored_readings: int,
) -> Tuple[Tuple[str, ...], str, Dict[str, Any]]:
    scf_reasons: List[str] = []
    evidence: Dict[str, Any] = {
        "evaluated_at": at,
        "source_kind": sig.scf_src_kind,
        "fallback_reason": sig.scf_fb_reason,
        "sampled_at": sig.scf_sampled_at,
        "arrived_at": sig.scf_arrived_at,
        "age_hours": round(sig.scf_age_hours, 3),
        "decay_factor": round(sig.scf_decay, 6),
        "source_credibility": round(source_cred, 6),
        "confidence": round(confidence, 6),
        "z_score": round(sig.scf_zscore, 6),
        "priority_score": round(priority, 6),
        "pit_ignored_readings": ignored_readings,
    }
    if contact == SCF_CONTACT_MEASURED:
        scf_reasons.append("SCF_BASIS_MEASURED_TELEMETRY")
        scf_reasons.append(f"SCF_BASIS_DECAY:{sig.scf_decay:.3f}")
        if sig.scf_age_hours >= 48.0:
            scf_reasons.append("SCF_BASIS_STALE_READING_DISCOUNTED")
        if floor is not None and margin is not None:
            scf_reasons.append(
                "SCF_GATE_MEASURED_PASS" if margin + 1e-9 >= 0 else "SCF_GATE_MEASURED_FAIL"
            )
        scf_txt = (
            f"查询时点 {at} 前有效实测读数 {sig.scf_canon_val:.3f}kN"
            f"（{sig.scf_sampled_at or '未知采样时间'} 采样 / "
            f"{sig.scf_arrived_at or '未知到达时间'} 到达，龄期 {_scf_fmt_hours(sig.scf_age_hours)}，"
            f"陈旧衰减系数 {sig.scf_decay:.3f}）"
        )
        if floor is not None and margin is not None:
            scf_txt += f"；实测荷载{'≥' if margin + 1e-9 >= 0 else '<'}询单下限 {floor:.2f}kN（余量 {margin:+.2f}kN），通过安全门控"
        scf_txt += f"；可信度 {confidence:.3f}=实测来源 1.000×衰减 {sig.scf_decay:.3f}，折减后有效荷载 {sig.scf_canon_val * confidence:.3f}kN，排序分 {priority:.3f}"
    else:
        scf_reasons.append("SCF_BASIS_LOST_CONTACT_NOMINAL_FALLBACK")
        scf_reasons.append(f"SCF_BASIS_FALLBACK_CREDIBILITY:{source_cred:.2f}")
        if sig.scf_fb_reason == "SCF_TELEMETRY_LATE_FALLBACK":
            scf_reasons.append("SCF_BASIS_LATE_READING_NOT_ARRIVED")
        if floor is not None and margin is not None:
            scf_reasons.append(
                "SCF_GATE_NOMINAL_PAPER_PASS" if margin + 1e-9 >= 0 else "SCF_GATE_NOMINAL_FAIL"
            )
        scf_txt = (
            f"查询时点 {at} 前无有效已到读数，判定为失联件（{sig.scf_fb_reason or 'SCF_NO_TELEMETRY'}），"
            f"采用目录标称荷载 {sig.scf_canon_val:.3f}kN 作兜底值；兜底来源可信度系数 {source_cred:.2f}，"
            f"综合可信度 {confidence:.3f}，折减后有效荷载 {sig.scf_canon_val * confidence:.3f}kN"
        )
        if sig.scf_fb_reason == "SCF_TELEMETRY_LATE_FALLBACK":
            scf_txt += "；曾回传的读数晚于查询时刻，按双时点规则不算已到"
        if floor is not None and margin is not None:
            scf_txt += f"；标称值相对下限 {floor:.2f}kN 的纸面上余量 {margin:+.2f}kN"
        scf_txt += "；仅在实测合格件凑不齐时以补位身份列入，不得凭标称荷载挤掉实测件，开演前须复测确认"
    if ignored_readings:
        scf_reasons.append(f"SCF_BASIS_PIT_IGNORED:{ignored_readings}")
        scf_txt += f"；该件另有 {ignored_readings} 条晚于查询时刻的读数未计为已到"
    scf_txt += "。"
    return tuple(scf_reasons), scf_txt, evidence


def _scf_exclusion_basis(
    *,
    kit_id: str,
    reason_code: str,
    load_value: float,
    load_source: str,
    floor: Optional[float],
    at: str,
    ignored_readings: int,
) -> TrussKitDispatchExclusion:
    if reason_code == SCF_GATE_MEASURED_BELOW_FLOOR:
        margin = None if floor is None else load_value - floor
        detail = f"measured {load_value:.3f}kN < floor {floor:.3f}kN"
        basis = (
            f"安全门控剔除 {kit_id}：查询时点 {at} 的有效实测荷载 {load_value:.3f}kN "
            f"低于询单承载下限 {floor:.2f}kN（余量 {margin:+.2f}kN），该件从召回池剔除，"
            f"不进入调拨排序"
        )
        if ignored_readings:
            basis += f"；{ignored_readings} 条晚于查询时刻回传的读数按规则不计入（未用于本次门控）"
    elif reason_code == SCF_GATE_NOMINAL_BELOW_FLOOR:
        margin = None if floor is None else load_value - floor
        detail = f"nominal {load_value:.3f}kN < floor {floor:.3f}kN"
        basis = (
            f"安全门控剔除 {kit_id}：失联件仅有的目录标称荷载 {load_value:.3f}kN "
            f"仍低于询单承载下限 {floor:.2f}kN（纸面余量 {margin:+.2f}kN），不具备补位资格"
        )
    else:
        detail = "kit not in visible/in-use snapshot"
        basis = f"防御性剔除 {kit_id}：不在当前可见/在租集合（禁租或有效窗口外），不参与调拨清单"
    return TrussKitDispatchExclusion(
        kit_id=kit_id,
        reason_code=reason_code,
        detail=detail,
        load_value_kn=load_value,
        load_source=load_source,
        floor_kn=floor,
        basis=basis,
    )


def scf_build_dispatch_list(
    *,
    query_text: str,
    evaluated_at: str,
    hits: Sequence[TrussKitRecallHit],
    items: Sequence[TrussKitCatalogItem],
    signals: Dict[str, TrussKitResolvedSignal],
    visible_ids: Optional[Sequence[str]] = None,
    floor_kn: Optional[float] = None,
    required_count: Optional[int] = None,
    limit: int = 5,
    fallback_credibility: float = SCF_NOMINAL_FALLBACK_CREDIBILITY,
    decay_half_life_h: float = SCF_READING_DECAY_HALF_LIFE_H,
    pit_diagnostics: Optional[Dict[str, Any]] = None,
) -> TrussKitDispatchList:
    """从既有召回命中与遥测信号构建调拨清单（门控 → 可信度排序 → 实测优先补位）。"""
    scf_floor = scf_coerce_floor(floor_kn)
    scf_demand = int(required_count) if required_count is not None and int(required_count) > 0 else max(1, int(limit or 1))
    scf_imap = {it.kit_id: it for it in items}
    scf_vset = set(str(k) for k in visible_ids) if visible_ids is not None else set(scf_imap)
    scf_diag = pit_diagnostics or {}
    scf_ignored_map: Dict[str, int] = dict(scf_diag.get("ignored_by_kit", {}) or {})

    scf_measured: List[_ScfDispatchCandidate] = []
    scf_lost: List[_ScfDispatchCandidate] = []
    scf_excluded: List[TrussKitDispatchExclusion] = []
    scf_eligible: List[str] = []

    for scf_hit in hits:
        scf_iid = scf_hit.kit_id
        scf_pack = scf_imap.get(scf_iid)
        scf_sig = signals.get(scf_iid)
        if scf_pack is None or scf_sig is None:
            continue
        scf_ignored_n = int(scf_sig.scf_pit_ignored_readings or scf_ignored_map.get(scf_iid, 0) or 0)

        if scf_iid not in scf_vset:
            scf_excluded.append(
                _scf_exclusion_basis(
                    kit_id=scf_iid,
                    reason_code=SCF_GATE_NOT_VISIBLE,
                    load_value=float(scf_sig.scf_canon_val),
                    load_source=scf_sig.scf_src_kind,
                    floor=scf_floor,
                    at=evaluated_at,
                    ignored_readings=scf_ignored_n,
                )
            )
            continue

        scf_contact = _scf_contact_of(scf_sig)
        scf_load = float(scf_sig.scf_canon_val)
        scf_source = scf_sig.scf_src_kind
        scf_source_cred = 1.0 if scf_contact == SCF_CONTACT_MEASURED else float(fallback_credibility)
        scf_conf = scf_credibility_factor(scf_source, float(scf_sig.scf_decay), float(fallback_credibility))
        scf_priority = scf_score_components(
            scf_hit.scf_rrf,
            scf_pack.scf_base_score,
            scf_sig.scf_zscore,
            scf_conf,
            scf_hit.scf_tier,
        )
        scf_margin = None if scf_floor is None else round(scf_load - scf_floor, 6)

        if scf_floor is not None:
            if scf_contact == SCF_CONTACT_MEASURED and scf_load + 1e-9 < scf_floor:
                scf_excluded.append(
                    _scf_exclusion_basis(
                        kit_id=scf_iid,
                        reason_code=SCF_GATE_MEASURED_BELOW_FLOOR,
                        load_value=scf_load,
                        load_source=scf_source,
                        floor=scf_floor,
                        at=evaluated_at,
                        ignored_readings=scf_ignored_n,
                    )
                )
                continue
            if scf_contact == SCF_CONTACT_LOST and scf_load + 1e-9 < scf_floor:
                scf_excluded.append(
                    _scf_exclusion_basis(
                        kit_id=scf_iid,
                        reason_code=SCF_GATE_NOMINAL_BELOW_FLOOR,
                        load_value=scf_load,
                        load_source=scf_source,
                        floor=scf_floor,
                        at=evaluated_at,
                        ignored_readings=scf_ignored_n,
                    )
                )
                continue

        scf_reasons, scf_basis, scf_evidence = _scf_build_candidate_basis(
            at=evaluated_at,
            sig=scf_sig,
            contact=scf_contact,
            confidence=scf_conf,
            source_cred=scf_source_cred,
            priority=scf_priority,
            floor=scf_floor,
            margin=scf_margin,
            ignored_readings=scf_ignored_n,
        )
        scf_cand = _ScfDispatchCandidate(
            hit=scf_hit,
            pack=scf_pack,
            sig=scf_sig,
            load_value=scf_load,
            load_source=scf_source,
            contact_state=scf_contact,
            confidence=scf_conf,
            source_credibility=scf_source_cred,
            priority_score=scf_priority,
            floor_margin=scf_margin,
            reasons=scf_reasons,
            basis=scf_basis,
            evidence=scf_evidence,
        )
        scf_eligible.append(scf_iid)
        if scf_contact == SCF_CONTACT_MEASURED:
            scf_measured.append(scf_cand)
        else:
            scf_lost.append(scf_cand)

    # 同类内按可信度折减后的融合排序分降序、kit_id 升序，保证结果确定性。
    scf_measured.sort(key=lambda c: (-c.priority_score, c.pack.kit_id))
    scf_lost.sort(key=lambda c: (-c.priority_score, c.pack.kit_id))

    # 两阶段配额：先用实测合格件满配需求，缺口才放行失联补位件。
    scf_chosen_measured = scf_measured[:scf_demand]
    scf_shortfall = max(0, scf_demand - len(scf_chosen_measured))
    scf_chosen_subs = scf_lost[:scf_shortfall]

    scf_items: List[TrussKitDispatchItem] = []
    scf_rank = 0
    for scf_cand, scf_role in (
        [(c, SCF_ROLE_MEASURED_PRIMARY) for c in scf_chosen_measured]
        + [(c, SCF_ROLE_LOST_CONTACT_SUBSTITUTE) for c in scf_chosen_subs]
    ):
        scf_rank += 1
        scf_items.append(
            TrussKitDispatchItem(
                kit_id=scf_cand.pack.kit_id,
                rigkit_title=scf_cand.pack.rigkit_title,
                truss_profile=scf_cand.pack.truss_profile,
                allocation_role=scf_role,
                contact_state=scf_cand.contact_state,
                load_value_kn=scf_cand.load_value,
                load_source=scf_cand.load_source,
                floor_kn=scf_floor,
                floor_margin_kn=scf_cand.floor_margin,
                confidence=scf_cand.confidence,
                decay_factor=float(scf_cand.sig.scf_decay),
                source_credibility=scf_cand.source_credibility,
                credible_load_kn=round(scf_cand.load_value * scf_cand.confidence, 6),
                zscore=float(scf_cand.sig.scf_zscore),
                priority_score=scf_cand.priority_score,
                list_rank=scf_rank,
                reasons=scf_cand.reasons,
                basis=scf_cand.basis,
                evidence=scf_cand.evidence,
            )
        )

    scf_unfilled = max(0, scf_demand - len(scf_items))
    if scf_floor is None:
        scf_status = SCF_DISPATCH_NO_FLOOR
    elif not scf_items and not scf_measured and not scf_lost:
        scf_status = SCF_DISPATCH_EMPTY
    elif scf_unfilled > 0:
        scf_status = SCF_DISPATCH_PARTIAL_SHORTFALL
    elif scf_chosen_subs:
        scf_status = SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES
    else:
        scf_status = SCF_DISPATCH_FULFILLED_MEASURED

    scf_pool_ids = tuple(
        str(k) for k in (scf_diag.get("standardization_reference_ids") or visible_ids or scf_imap.keys())
    )
    scf_basis_notes = _scf_build_basis_notes(
        at=evaluated_at,
        floor=scf_floor,
        demand=scf_demand,
        ignored_total=int(scf_diag.get("readings_ignored_as_not_arrived", 0) or 0),
        ignored_map=scf_ignored_map,
        excluded=scf_excluded,
        measured_n=len(scf_measured),
        lost_n=len(scf_lost),
        chosen_measured_n=len(scf_chosen_measured),
        chosen_sub_n=len(scf_chosen_subs),
        unfilled=scf_unfilled,
        pool_ids=scf_pool_ids,
        fallback_credibility=float(fallback_credibility),
        decay_half_life_h=float(decay_half_life_h),
    )

    return TrussKitDispatchList(
        scf_status=scf_status,
        scf_query_text=query_text,
        scf_evaluated_at=evaluated_at,
        scf_floor_kn=scf_floor,
        scf_required_count=scf_demand,
        scf_items=tuple(scf_items),
        scf_excluded=tuple(scf_excluded),
        scf_measured_qualified_n=len(scf_measured),
        scf_lost_candidate_n=len(scf_lost),
        scf_selected_measured_n=len(scf_chosen_measured),
        scf_selected_substitute_n=len(scf_chosen_subs),
        scf_unfilled_slots=scf_unfilled,
        scf_fulfilled=scf_unfilled == 0,
        scf_eligible_ids=tuple(scf_eligible),
        scf_standardization_pool=scf_pool_ids,
        scf_basis_notes=tuple(scf_basis_notes),
        scf_pit_diagnostics=dict(scf_diag),
    )


def _scf_build_basis_notes(
    *,
    at: str,
    floor: Optional[float],
    demand: int,
    ignored_total: int,
    ignored_map: Dict[str, int],
    excluded: Sequence[TrussKitDispatchExclusion],
    measured_n: int,
    lost_n: int,
    chosen_measured_n: int,
    chosen_sub_n: int,
    unfilled: int,
    pool_ids: Tuple[str, ...],
    fallback_credibility: float,
    decay_half_life_h: float,
) -> List[str]:
    scf_notes: List[str] = [
        f"评估时点 {at}：仅采纳 sampled_at≤{at} 且 arrived_at≤{at} 的双时点有效读数；"
        f"晚于查询时刻回传或采样的读数不算已到（本次共忽略 {ignored_total} 条"
        + (f"，分布 {dict(sorted(ignored_map.items()))}" if ignored_map else "")
        + "）。",
        f"可信度折减口径：实测件按采样龄期以 {decay_half_life_h:g}h 半衰期指数衰减；"
        f"失联件无有效实测，采用目录标称兜底值并施加 {fallback_credibility:g} 的来源可信度系数；"
        "排序分对陈旧读数与兜底值同步折减。",
        "标准化（z 分）参照总体仅含当前可见、未禁租且窗口有效的在用件："
        + (", ".join(pool_ids) if pool_ids else "（空）")
        + "；已禁租件即使补报极端荷载也不参与均值/标准差，不能拉偏在用件标准化得分。",
        "补位编排：先按折减后排序满配实测合格件，需求缺口再由通过纸面下限的失联件以"
        "「失联补位」角色填充；失联件不得凭标称荷载越过实测件，补位件开演前须复测。",
    ]
    if floor is None:
        scf_notes.append(f"本次询单未显式给出承载下限，不执行荷载硬门控；清单按需求 {demand} 件做角色分层与可信度排序。")
    else:
        scf_notes.append(
            f"询单承载下限 {floor:.3f}kN、需求 {demand} 件；门控剔除 {len(excluded)} 件"
            + (f"：{', '.join(ex.kit_id + '(' + ex.reason_code + ')' for ex in excluded)}" if excluded else "")
            + "。"
        )
    scf_notes.append(
        f"盘点结果：实测合格候选 {measured_n} 件、失联可补位候选 {lost_n} 件；"
        f"清单列入实测主配 {chosen_measured_n} 件、失联补位 {chosen_sub_n} 件，缺口 {unfilled} 件。"
    )
    return scf_notes
