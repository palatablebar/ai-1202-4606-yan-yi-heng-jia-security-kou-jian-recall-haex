"""调拨清单服务：把既有召回结果、可见性快照与遥测信号包编排为调拨清单。"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, Optional, Sequence

from scaffoldkit.dispatch_allocation.allocator import scf_build_dispatch_list
from scaffoldkit.dispatch_allocation.contracts import TrussKitDispatchList
from scaffoldkit.fatigue_metrics.contracts import TrussKitSignalBundle
from scaffoldkit.kit_candidates.contracts import TrussKitRecallResult
from scaffoldkit.load_interlock.contracts import TrussKitVisibilitySnapshot
from scaffoldkit.truss_registry.contracts import TrussKitCatalogItem


class TrussKitDispatchService:
    """无状态编排服务（数据库访问仍由上游遥测/台账服务完成）。"""

    def __init__(self, scf_conn: Optional[sqlite3.Connection] = None) -> None:
        self._scf_conn = scf_conn

    def build_scf_dispatch_list(
        self,
        *,
        query_text: str,
        evaluated_at: str,
        recall_result: TrussKitRecallResult,
        rig_packs: Sequence[TrussKitCatalogItem],
        signal_bundle: TrussKitSignalBundle,
        visibility: Optional[TrussKitVisibilitySnapshot] = None,
        min_load_kn: Optional[float] = None,
        required_count: Optional[int] = None,
        limit: int = 5,
        fallback_credibility: float = 0.5,
        decay_half_life_h: float = 24.0,
    ) -> TrussKitDispatchList:
        scf_visible = visibility.scf_visible_ids if visibility is not None else None
        return scf_build_dispatch_list(
            query_text=query_text,
            evaluated_at=evaluated_at,
            hits=recall_result.scf_hits,
            items=rig_packs,
            signals=signal_bundle.scf_signals,
            visible_ids=scf_visible,
            floor_kn=min_load_kn,
            required_count=required_count,
            limit=limit,
            fallback_credibility=fallback_credibility,
            decay_half_life_h=decay_half_life_h,
            pit_diagnostics=signal_bundle.scf_pit_diagnostics,
        )

    def serialize_scf_dispatch(
        self,
        dispatch: TrussKitDispatchList,
    ) -> Dict[str, Any]:
        return dispatch.serialize_scf_dispatch()
