from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scaffoldkit.truss_registry.contracts import TrussKitCatalogItem
from scaffoldkit.fatigue_metrics.contracts import (
    TrussKitGuardrailSummary,
    TrussKitResolvedSignal,
    TrussKitTelemetryPoint,
)

_SCF_PRI_UNIT = "kN"
_SCF_ALT_UNIT = "N"
_SCF_ALT_SCALE = Decimal("0.0010000000")

#: 兜底（目录标称）值相对实测读数的可信度上限：标称值只能作为补位依据，
#: 不得凭标称荷载在排序中越过同档实测件。
SCF_NOMINAL_FALLBACK_CREDIBILITY = 0.5
#: 实测读数可信度的陈旧衰减半衰期（小时），与 scf_time_decay 默认口径一致。
SCF_READING_DECAY_HALF_LIFE_H = 24.0

SCF_CONTACT_MEASURED = "SCF_CONTACT_MEASURED"
SCF_CONTACT_LOST = "SCF_CONTACT_LOST_CONTACT"


def scf_convert_to_canonical_unit(scf_val: float, scf_unit: str) -> Tuple[float, str]:
    scf_cu = scf_unit.strip()
    scf_dv = Decimal(str(scf_val))
    if scf_cu == _SCF_PRI_UNIT:
        scf_q = scf_dv.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return float(scf_q), _SCF_PRI_UNIT
    if scf_cu == _SCF_ALT_UNIT:
        scf_c = (scf_dv * _SCF_ALT_SCALE).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return float(scf_c), _SCF_PRI_UNIT
    raise ValueError(f"SCF_UNSUPPORTED_UNIT: {scf_cu}")


def scf_standardization_stats(scf_vals: Dict[str, float], scf_eps: float = 1e-9) -> Tuple[float, float]:
    """以 Welford 在线算法求参照总体的均值与总体标准差（含 eps 防除零）。"""
    if not scf_vals:
        return 0.0, math.sqrt(scf_eps)
    scf_n = 0
    scf_mu = 0.0
    scf_m2 = 0.0
    for scf_k in sorted(scf_vals):
        scf_x = float(scf_vals[scf_k])
        scf_n += 1
        scf_d1 = scf_x - scf_mu
        scf_mu += scf_d1 / scf_n
        scf_d2 = scf_x - scf_mu
        scf_m2 += scf_d1 * scf_d2
    scf_var = max(0.0, scf_m2 / scf_n)
    return scf_mu, math.sqrt(scf_var + scf_eps)


def scf_welford_standardize(scf_vals: Dict[str, float], scf_eps: float = 1e-9) -> Dict[str, float]:
    if not scf_vals:
        return {}
    scf_mu, scf_den = scf_standardization_stats(scf_vals, scf_eps)
    return {scf_k: (float(scf_vals[scf_k]) - scf_mu) / scf_den for scf_k in scf_vals}


def scf_credibility_factor(
    scf_src_kind: str,
    scf_decay: float,
    scf_fallback_credibility: float = SCF_NOMINAL_FALLBACK_CREDIBILITY,
) -> float:
    """可信度 = 来源可信度 × 陈旧衰减。

    实测遥测来源可信度为 1，再乘按采样龄期的指数衰减；目录标称兜底值没有
    实测来源，来源可信度被压到 ``scf_fallback_credibility``（默认 0.5），
    其 decay 恒为 1，从而保证兜底值不会以满可信度参与排序。
    """
    scf_dec = max(0.0, min(1.0, float(scf_decay)))
    if scf_src_kind == "telemetry_live":
        scf_src_cred = 1.0
    else:
        scf_src_cred = max(0.0, min(1.0, float(scf_fallback_credibility)))
    return round(scf_src_cred * scf_dec, 6)


def scf_time_decay(scf_samp_iso: str, scf_at: str, scf_hl_h: float = SCF_READING_DECAY_HALF_LIFE_H) -> float:
    scf_t0 = datetime.fromisoformat(scf_samp_iso.replace("Z", "+00:00"))
    scf_t1 = datetime.fromisoformat(scf_at.replace("Z", "+00:00"))
    scf_age = max(0.0, (scf_t1 - scf_t0).total_seconds() / 3600.0)
    return math.exp(-math.log(2.0) * scf_age / max(1.0, scf_hl_h))


def scf_reading_age_hours(scf_samp_iso: str, scf_at: str) -> float:
    scf_t0 = datetime.fromisoformat(scf_samp_iso.replace("Z", "+00:00"))
    scf_t1 = datetime.fromisoformat(scf_at.replace("Z", "+00:00"))
    return max(0.0, (scf_t1 - scf_t0).total_seconds() / 3600.0)


def scf_compute_srm_guardrail(
    scf_readings: Sequence[TrussKitTelemetryPoint],
    scf_at: str,
) -> TrussKitGuardrailSummary:
    _ = (scf_readings, scf_at)
    return TrussKitGuardrailSummary()


def scf_resolve_point_in_time_signals(
    rig_packs: Sequence[TrussKitCatalogItem],
    scf_readings: Sequence[TrussKitTelemetryPoint],
    scf_at: str,
    scf_reference_ids: Optional[Sequence[str]] = None,
    scf_decay_half_life_h: float = SCF_READING_DECAY_HALF_LIFE_H,
    scf_fallback_credibility: float = SCF_NOMINAL_FALLBACK_CREDIBILITY,
) -> Dict[str, TrussKitResolvedSignal]:
    """按查询时点解析每件器材的可用荷载信号。

    双时点门控：只有 ``sampled_at <= at`` 且 ``arrived_at <= at`` 的读数才算
    已到；晚于查询时刻回传（或采样）的读数一律不进入最新值选择，仅登记到
    ``scf_pit_ignored_readings`` 供清单写明依据。

    标准化得分的均值/标准差只取自 ``scf_reference_ids``（通常是当前可见、未
    禁租的在用件）；已禁租件即使补报极端荷载也不参与参照总体统计，但其 z
    仍按同一参照分布计算，避免拉偏在用件得分。``scf_reference_ids=None`` 时
    退化为对全部目录件标准化（保持旧调用方行为）。
    """
    scf_latest: Dict[str, TrussKitTelemetryPoint] = {}
    scf_late = set()
    scf_ignored: Dict[str, int] = {}
    for scf_obs in scf_readings:
        if scf_obs.scf_sampled_at <= scf_at and scf_obs.scf_arrived_at <= scf_at:
            scf_prev = scf_latest.get(scf_obs.kit_id)
            if scf_prev is None or (scf_obs.scf_sampled_at, scf_obs.scf_arrived_at) >= (scf_prev.scf_sampled_at, scf_prev.scf_arrived_at):
                scf_latest[scf_obs.kit_id] = scf_obs
        else:
            scf_late.add(scf_obs.kit_id)
            scf_ignored[scf_obs.kit_id] = scf_ignored.get(scf_obs.kit_id, 0) + 1

    scf_nums: Dict[str, float] = {}
    scf_meta: Dict[str, Tuple[str, str, str, float, str, str, float]] = {}
    for rig_pack in sorted(rig_packs, key=lambda x: x.kit_id):
        scf_obs = scf_latest.get(rig_pack.kit_id)
        if scf_obs is not None:
            try:
                scf_cv, _ = scf_convert_to_canonical_unit(scf_obs.scf_obs_val, scf_obs.scf_obs_unit)
                scf_dc = scf_time_decay(scf_obs.scf_sampled_at, scf_at, scf_decay_half_life_h)
                scf_age = scf_reading_age_hours(scf_obs.scf_sampled_at, scf_at)
                scf_nums[rig_pack.kit_id] = scf_cv
                scf_meta[rig_pack.kit_id] = (
                    "telemetry_live",
                    scf_obs.scf_schema_ver,
                    "",
                    scf_dc,
                    scf_obs.scf_sampled_at,
                    scf_obs.scf_arrived_at,
                    scf_age,
                )
                continue
            except ValueError:
                pass
        scf_fbr = "SCF_TELEMETRY_LATE_FALLBACK" if rig_pack.kit_id in scf_late else "SCF_CATALOG_NOMINAL_FALLBACK"
        scf_nums[rig_pack.kit_id] = float(rig_pack.safe_load_kn)
        scf_meta[rig_pack.kit_id] = ("catalog_fallback", "nominal", scf_fbr, 1.0, "", "", 0.0)

    if scf_reference_ids is None:
        scf_ref_vals = dict(scf_nums)
    else:
        scf_ref_set = {str(k) for k in scf_reference_ids}
        scf_ref_vals = {k: v for k, v in scf_nums.items() if k in scf_ref_set}
    scf_mu, scf_den = scf_standardization_stats(scf_ref_vals)
    scf_zmap = {scf_iid: (scf_nums[scf_iid] - scf_mu) / scf_den for scf_iid in scf_nums}

    scf_res: Dict[str, TrussKitResolvedSignal] = {}
    for scf_iid in sorted(scf_nums):
        scf_sk, scf_sv, scf_fb, scf_dc, scf_sa, scf_ia, scf_age = scf_meta[scf_iid]
        scf_conf = scf_credibility_factor(scf_sk, scf_dc, scf_fallback_credibility)
        scf_contact = SCF_CONTACT_MEASURED if scf_sk == "telemetry_live" else SCF_CONTACT_LOST
        scf_res[scf_iid] = TrussKitResolvedSignal(
            kit_id=scf_iid,
            scf_canon_val=scf_nums[scf_iid],
            scf_obs_unit=_SCF_PRI_UNIT,
            scf_zscore=scf_zmap.get(scf_iid, 0.0),
            scf_src_kind=scf_sk,
            scf_schema_ver=scf_sv,
            scf_fb_reason=scf_fb,
            scf_decay=scf_dc,
            scf_confidence=scf_conf,
            scf_contact_state=scf_contact,
            scf_sampled_at=scf_sa,
            scf_arrived_at=scf_ia,
            scf_age_hours=scf_age,
            scf_pit_ignored_readings=scf_ignored.get(scf_iid, 0),
        )
    return scf_res


def scf_build_pit_diagnostics(
    rig_packs: Sequence[TrussKitCatalogItem],
    scf_readings: Sequence[TrussKitTelemetryPoint],
    scf_at: str,
    scf_reference_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """汇总双时点门控与标准化参照池的可观测依据（供调拨清单写明）。"""
    scf_ignored_total = 0
    scf_ignored_by_kit: Dict[str, int] = {}
    scf_late_arrival_kits = set()
    for scf_obs in scf_readings:
        if not (scf_obs.scf_sampled_at <= scf_at and scf_obs.scf_arrived_at <= scf_at):
            scf_ignored_total += 1
            scf_ignored_by_kit[scf_obs.kit_id] = scf_ignored_by_kit.get(scf_obs.kit_id, 0) + 1
            scf_late_arrival_kits.add(scf_obs.kit_id)
    scf_ref = tuple(sorted({str(k) for k in (scf_reference_ids or [it.kit_id for it in rig_packs])}))
    return {
        "evaluated_at": scf_at,
        "pit_rule": "sampled_at<=at AND arrived_at<=at",
        "readings_total": len(scf_readings),
        "readings_ignored_as_not_arrived": scf_ignored_total,
        "ignored_by_kit": dict(sorted(scf_ignored_by_kit.items())),
        "late_arrival_kits": tuple(sorted(scf_late_arrival_kits)),
        "standardization_reference_ids": list(scf_ref),
        "standardization_pool_rule": "visible_in_use_only" if scf_reference_ids is not None else "all_catalog",
    }
