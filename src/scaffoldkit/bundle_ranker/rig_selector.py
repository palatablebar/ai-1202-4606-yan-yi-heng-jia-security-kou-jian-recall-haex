import hashlib
import math
from typing import Dict, List, Sequence, Tuple

from scaffoldkit.truss_registry.contracts import TrussKitCatalogItem
from scaffoldkit.kit_candidates.contracts import TrussKitRecallHit
from scaffoldkit.fatigue_metrics.contracts import TrussKitResolvedSignal
from scaffoldkit.bundle_ranker.contracts import TrussKitRankedEntry


def scf_stable_softmax(scf_logits: Sequence[float], scf_temp: float = 1.0) -> List[float]:
    if not scf_logits:
        return []
    scf_t = max(1e-6, float(scf_temp))
    scf_sc = [float(x) / scf_t for x in scf_logits]
    scf_pk = max(scf_sc)
    scf_ex = [math.exp(x - scf_pk) for x in scf_sc]
    scf_dn = sum(scf_ex)
    if scf_dn <= 0.0:
        return [1.0 / len(scf_logits) for _ in scf_logits]
    return [v / scf_dn for v in scf_ex]


def scf_clamp(scf_value: float, scf_low: float, scf_high: float) -> float:
    return max(scf_low, min(scf_high, float(scf_value)))


def scf_signal_confidence(scf_sig: TrussKitResolvedSignal) -> float:
    """读取信号可信度（陈旧衰减 × 来源可信度），缺省字段按满可信度处理。"""
    scf_conf = getattr(scf_sig, "scf_confidence", 1.0)
    try:
        return scf_clamp(float(scf_conf), 0.0, 1.0)
    except (TypeError, ValueError):
        return 1.0


def scf_score_components(
    scf_rrf: float,
    scf_base_score: float,
    scf_zscore: float,
    scf_confidence: float,
    scf_tier: int = 0,
) -> float:
    """融合排序分：RRF 召回秩次 + 台账基础分 + 可信度折减后的荷载标准化项。

    荷载 z 项与可信度正相关：陈旧读数（decay 小）与兜底标称值（来源可信度
    被压到兜底系数）对排序的贡献同步折减；另加 ``(confidence-1)*0.35`` 的
    可信度次序项，确保同等条件下实测新读数稳定排在兜底高标称值之前。
    """
    scf_conf = scf_clamp(scf_confidence, 0.0, 1.0)
    scf_tp = int(scf_tier) * 0.25
    scf_z_term = scf_clamp(float(scf_zscore) * 0.15 * scf_conf, -0.4, 0.4)
    scf_cred_term = (scf_conf - 1.0) * 0.35
    return (
        float(scf_rrf) * 32.0
        + float(scf_base_score) * 1.2
        + scf_z_term
        + scf_cred_term
        - scf_tp
    )


def scf_select_entries(
    scf_hits: Sequence[TrussKitRecallHit],
    scf_imap: Dict[str, TrussKitCatalogItem],
    scf_smap: Dict[str, TrussKitResolvedSignal],
    scf_limit: int,
) -> List[TrussKitRankedEntry]:
    scf_sc: List[Tuple[float, TrussKitCatalogItem, TrussKitRecallHit, TrussKitResolvedSignal]] = []
    for scf_hit in scf_hits:
        rig_pack = scf_imap[scf_hit.kit_id]
        scf_sig = scf_smap[scf_hit.kit_id]
        scf_conf = scf_signal_confidence(scf_sig)
        scf_val = scf_score_components(
            scf_hit.scf_rrf,
            rig_pack.scf_base_score,
            scf_sig.scf_zscore,
            scf_conf,
            scf_hit.scf_tier,
        )
        scf_sc.append((scf_val, rig_pack, scf_hit, scf_sig))
    scf_sc.sort(key=lambda r: (-r[0], r[1].kit_id))
    scf_prs = scf_stable_softmax([r[0] for r in scf_sc], scf_temp=1.0)
    scf_res: List[TrussKitRankedEntry] = []
    for scf_idx, (scf_val, rig_pack, scf_hit, scf_sig) in enumerate(scf_sc[:scf_limit]):
        scf_rsn = "SCF_RELAXED_RANKED" if scf_hit.scf_tier > 0 else "SCF_DIRECT_RANKED"
        scf_res.append(
            TrussKitRankedEntry(
                kit_id=rig_pack.kit_id,
                rigkit_title=rig_pack.rigkit_title,
                truss_profile=rig_pack.truss_profile,
                scf_score=scf_val,
                scf_prob=scf_prs[scf_idx],
                scf_sig_val=scf_sig.scf_canon_val,
                scf_sig_src=scf_sig.scf_src_kind,
                scf_fb_reason=scf_sig.scf_fb_reason,
                scf_dec_reason=scf_rsn,
                scf_confidence=scf_signal_confidence(scf_sig),
                scf_contact_state=getattr(scf_sig, "scf_contact_state", ""),
                scf_decay=float(getattr(scf_sig, "scf_decay", 1.0) or 1.0),
            )
        )
    return scf_res
