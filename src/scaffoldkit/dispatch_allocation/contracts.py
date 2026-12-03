"""M8 询单承载下限驱动的成套扣件调拨清单契约。

业务语义（与任务描述逐条对应）：

- 调拨清单从既有扣件召回入口（``recall-kits`` / ``POST /api/v1/kits`` /
  ``KitDispatchPipeline.execute_scf_query``）派生，不另起检索链路；
- ``min_load_kn`` 为询单承载下限（kN，兼容 N 输入换算）；
- 实测荷载低于下限的件由安全门控从召回池剔除（``SCF_DISPATCH_MEASURED_BELOW_FLOOR``）；
- 查询时点之后才回传的读数不计入已到，失联件（无查询时点前有效读数）只能以
  ``SCF_ROLE_LOST_CONTACT_SUBSTITUTE`` 身份补位；
- 排序对陈旧读数（时间衰减）与兜底标称值（来源可信度折减）计可信度，实测合格件
  先满配，缺口才由失联补位件填充，防止标称高值挤掉实测件；
- 清单每件与整单都输出可审计的依据（``basis`` / ``reasons`` / ``evidence``）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


#: 分配角色：实测主配件（通过荷载下限门控的在租实测件）。
SCF_ROLE_MEASURED_PRIMARY = "SCF_ROLE_MEASURED_PRIMARY"
#: 分配角色：失联补位件（无查询时点前有效回传，凭目录标称值通过纸面前限，
#: 仅在实测件凑不齐时补位，开演前须复测确认）。
SCF_ROLE_LOST_CONTACT_SUBSTITUTE = "SCF_ROLE_LOST_CONTACT_SUBSTITUTE"

#: 接触状态：有查询时点前有效实测读数（读数可能陈旧，可信度另行折减）。
SCF_CONTACT_MEASURED = "SCF_CONTACT_MEASURED"
#: 接触状态：失联（无有效已到读数，使用标称/兜底值；含仅有晚到读数的情形）。
SCF_CONTACT_LOST = "SCF_CONTACT_LOST_CONTACT"

#: 清单总体状态：需求数量全部由实测件满足。
SCF_DISPATCH_FULFILLED_MEASURED = "SCF_DISPATCH_FULFILLED_MEASURED"
#: 清单总体状态：实测件不足，已用失联补位件补齐（仍需开演前复测）。
SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES = "SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES"
#: 清单总体状态：合格件（含补位）仍凑不齐需求数量。
SCF_DISPATCH_PARTIAL_SHORTFALL = "SCF_DISPATCH_PARTIAL_SHORTFALL"
#: 清单总体状态：没有任何通过安全门控的候选。
SCF_DISPATCH_EMPTY = "SCF_DISPATCH_EMPTY"
#: 未指定承载下限时的状态（仅做可信度排序与角色分层，不做荷载门控）。
SCF_DISPATCH_NO_FLOOR = "SCF_DISPATCH_NO_FLOOR"

#: 剔除原因：实测（点时点有效、单位归一后）荷载低于询单下限，安全门控硬剔除。
SCF_GATE_MEASURED_BELOW_FLOOR = "SCF_DISPATCH_MEASURED_LOAD_BELOW_FLOOR"
#: 剔除原因：失联件目录标称值本身低于下限，纸面上也不满足询单。
SCF_GATE_NOMINAL_BELOW_FLOOR = "SCF_DISPATCH_NOMINAL_LOAD_BELOW_FLOOR"
#: 剔除原因：候选不在可见/在租集合（禁租或窗口失效），理论上不应进入召回，
#: 防御性记录。
SCF_GATE_NOT_VISIBLE = "SCF_DISPATCH_NOT_VISIBLE"


@dataclass(frozen=True)
class TrussKitDispatchItem:
    """调拨清单中的一行（一件调拨扣件成套包）。"""

    kit_id: str
    rigkit_title: str
    truss_profile: str
    allocation_role: str
    contact_state: str
    load_value_kn: float
    load_source: str
    floor_kn: Optional[float]
    floor_margin_kn: Optional[float]
    confidence: float
    decay_factor: float
    source_credibility: float
    credible_load_kn: float
    zscore: float
    priority_score: float
    list_rank: int
    reasons: Tuple[str, ...] = field(default_factory=tuple)
    basis: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)

    def serialize_scf_dispatch_item(self) -> Dict[str, Any]:
        return {
            "kit_id": self.kit_id,
            "title": self.rigkit_title,
            "truss_profile": self.truss_profile,
            "allocation_role": self.allocation_role,
            "role_label": (
                "实测主配" if self.allocation_role == SCF_ROLE_MEASURED_PRIMARY else "失联补位"
            ),
            "contact_state": self.contact_state,
            "load": {
                "value_kn": round(self.load_value_kn, 6),
                "source": self.load_source,
                "floor_kn": self.floor_kn,
                "margin_kn": None if self.floor_margin_kn is None else round(self.floor_margin_kn, 6),
                "passes_floor_gate": bool(
                    self.floor_kn is None or self.load_value_kn + 1e-9 >= self.floor_kn
                ),
            },
            "credibility": {
                "confidence": round(self.confidence, 6),
                "decay_factor": round(self.decay_factor, 6),
                "source_credibility": round(self.source_credibility, 6),
                "credible_load_kn": round(self.credible_load_kn, 6),
                "z_score": round(self.zscore, 6),
            },
            "priority_score": round(self.priority_score, 6),
            "list_rank": self.list_rank,
            "reasons": list(self.reasons),
            "basis": self.basis,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class TrussKitDispatchExclusion:
    """被安全门控或可见性规则挡在调拨池外的候选及其依据。"""

    kit_id: str
    reason_code: str
    detail: str
    load_value_kn: float
    load_source: str
    floor_kn: Optional[float]
    basis: str

    def serialize_scf_exclusion(self) -> Dict[str, Any]:
        return {
            "kit_id": self.kit_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "load_value_kn": round(self.load_value_kn, 6),
            "load_source": self.load_source,
            "floor_kn": self.floor_kn,
            "basis": self.basis,
        }


@dataclass(frozen=True)
class TrussKitDispatchList:
    """按询单承载下限编排的成套扣件调拨清单（含补位判断与全部依据）。"""

    scf_status: str
    scf_query_text: str
    scf_evaluated_at: str
    scf_floor_kn: Optional[float]
    scf_required_count: int
    scf_items: Tuple[TrussKitDispatchItem, ...] = field(default_factory=tuple)
    scf_excluded: Tuple[TrussKitDispatchExclusion, ...] = field(default_factory=tuple)
    scf_measured_qualified_n: int = 0
    scf_lost_candidate_n: int = 0
    scf_selected_measured_n: int = 0
    scf_selected_substitute_n: int = 0
    scf_unfilled_slots: int = 0
    scf_fulfilled: bool = False
    scf_eligible_ids: Tuple[str, ...] = field(default_factory=tuple)
    scf_standardization_pool: Tuple[str, ...] = field(default_factory=tuple)
    scf_basis_notes: Tuple[str, ...] = field(default_factory=tuple)
    scf_pit_diagnostics: Dict[str, Any] = field(default_factory=dict)

    def serialize_scf_dispatch(self) -> Dict[str, Any]:
        return {
            "list_type": "scaffoldkit_transfer_dispatch",
            "status_code": self.scf_status,
            "status_label": _SCF_STATUS_LABELS.get(self.scf_status, self.scf_status),
            "query_text": self.scf_query_text,
            "evaluated_at": self.scf_evaluated_at,
            "load_floor_kn": self.scf_floor_kn,
            "required_count": self.scf_required_count,
            "items": [it.serialize_scf_dispatch_item() for it in self.scf_items],
            "allocation": {
                "selected_total": len(self.scf_items),
                "selected_measured": self.scf_selected_measured_n,
                "selected_substitutes": self.scf_selected_substitute_n,
                "measured_qualified_pool": self.scf_measured_qualified_n,
                "lost_contact_candidates": self.scf_lost_candidate_n,
                "unfilled_slots": self.scf_unfilled_slots,
                "fulfilled": self.scf_fulfilled,
            },
            "excluded": [ex.serialize_scf_exclusion() for ex in self.scf_excluded],
            "eligible_kit_ids": list(self.scf_eligible_ids),
            "standardization_reference_pool": list(self.scf_standardization_pool),
            "basis_notes": list(self.scf_basis_notes),
            "pit_diagnostics": dict(self.scf_pit_diagnostics),
        }


_SCF_STATUS_LABELS: Dict[str, str] = {
    SCF_DISPATCH_FULFILLED_MEASURED: "实测件足额配齐",
    SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES: "实测不足，失联补位件已补齐（开演前须复测）",
    SCF_DISPATCH_PARTIAL_SHORTFALL: "合格件凑不齐，存在缺口",
    SCF_DISPATCH_EMPTY: "无通过安全门控的候选",
    SCF_DISPATCH_NO_FLOOR: "未指定承载下限，按可信度排序分层",
}
