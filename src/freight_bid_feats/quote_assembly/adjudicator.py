"""Per-bid basis adjudication: verified lane average vs hierarchical cold start.

When the filtered lane history meets the policy threshold the computed lane
average rate becomes the ``lane_prior_rate`` feature slot (mask observed).
Otherwise the bid is adjudicated onto the existing
``lane -> province_pair -> global`` cold-start hierarchy; if cold start is
disabled by policy the affected bid is denied with an explicit basis code and
the rest of the batch still proceeds.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from freight_bid_feats.cold_lane_fallback.contracts import FallbackResolution
from freight_bid_feats.quote_assembly.contracts import (
    BASIS_COLD_GLOBAL,
    BASIS_COLD_LANE_PRIOR,
    BASIS_COLD_PROVINCE_PAIR,
    BASIS_DENIED_NO_BASIS,
    BASIS_HISTORICAL_LANE_AVERAGE,
    BID_STATUS_DENIED,
    BID_STATUS_ISSUED,
    BidAdjudication,
    LanePriceStats,
    QuoteAdjudicationPolicy,
)


_SCOPE_BASIS_CODE = {
    "lane": BASIS_COLD_LANE_PRIOR,
    "province_pair": BASIS_COLD_PROVINCE_PAIR,
    "global": BASIS_COLD_GLOBAL,
}

_SCOPE_LABEL_ZH = {
    "lane": "本线路级冷启先验（lane prior）",
    "province_pair": "省对走廊级冷启先验（province_pair prior）",
    "global": "全局冷启先验（global prior）",
}


@dataclass(frozen=True)
class AdjudicationOutcome:
    """Result for one bid: verdict plus the fallback resolution to pack."""

    adjudication: BidAdjudication
    effective_fallback: FallbackResolution | None


def _bid_distance(bid: dict[str, Any]) -> float | None:
    try:
        value = bid.get("distance_km")
        if value is None or value == "":
            return None
        num = float(value)
        return num if num > 0.0 else None
    except (TypeError, ValueError):
        return None


def _describe_historical(stats: LanePriceStats, policy: QuoteAdjudicationPolicy) -> str:
    parts = [
        f"本线路 {stats.lane_code} 在报价截止 {stats.quote_cutoff_utc} 前已完结、"
        f"且在出帧时刻 {stats.frame_as_of_utc} 前未被撤回的运单共 {stats.eligible_count} 单"
        f"（阈值 {policy.min_lane_history_samples} 单）",
        f"历史均价 {stats.average_price_yuan:.2f} 元/单" if stats.average_price_yuan is not None else "历史均价不可算",
    ]
    if stats.average_rate_per_km is not None:
        parts.append(f"折合线路均价 {stats.average_rate_per_km:.4f} 元/km（{stats.rate_basis}）并写入特征 lane_prior_rate")
    exclusions = []
    if stats.withdrawn_excluded_count:
        exclusions.append(f"撤回剔除 {stats.withdrawn_excluded_count}")
    if stats.uncompleted_excluded_count:
        exclusions.append(f"未完结剔除 {stats.uncompleted_excluded_count}")
    if stats.future_completion_excluded_count:
        exclusions.append(f"报价时点后完结剔除 {stats.future_completion_excluded_count}")
    if stats.missing_ts_excluded_count:
        exclusions.append(f"缺完结时间剔除 {stats.missing_ts_excluded_count}")
    if stats.invalid_price_excluded_count:
        exclusions.append(f"无效价剔除 {stats.invalid_price_excluded_count}")
    if exclusions:
        parts.append("过滤明细：" + "、".join(exclusions))
    return "；".join(parts) + "，依据=结算证据因果均值（HISTORICAL_LANE_AVERAGE）。"


def _describe_cold(stats: LanePriceStats, fb: FallbackResolution) -> str:
    basis_zh = _SCOPE_LABEL_ZH.get(fb.resolved_scope, fb.resolved_scope)
    text = (
        f"线路 {stats.lane_code} 合格历史价仅 {stats.eligible_count} 单"
        f"（低于阈值），历史均价不足以直接出帧；裁定改用{basis_zh}"
        f"：scope_key={fb.resolved_key}，prior_rate={fb.prior_rate_per_km:.4f} 元/km，"
        f"校准置信度={fb.calibrated_confidence:.4f}，OOD 距离={fb.ood_distance:.4f}"
    )
    if fb.ood_rejected:
        text += "，触发 OOD 拒识门限，置信度已限幅 <=0.25，模型侧应降权使用"
    text += f"；机器原因码={fb.fallback_reason}（{_SCOPE_BASIS_CODE.get(fb.resolved_scope, fb.fallback_reason)}）。"
    return text


class QuoteBasisAdjudicator:
    """Decides the price basis for each affected bid and builds the receipt verdict."""

    def __init__(self, fallback_service: Any, policy: QuoteAdjudicationPolicy | None = None) -> None:
        self._fallback = fallback_service
        self._policy = policy or QuoteAdjudicationPolicy()

    @property
    def policy(self) -> QuoteAdjudicationPolicy:
        return self._policy

    def adjudicate(
        self,
        bid: dict[str, Any],
        stats: LanePriceStats,
        edition: Any,
    ) -> AdjudicationOutcome:
        bid_id = str(bid.get("bid_id") or bid.get("sample_id") or stats.lane_code)
        lane_code = stats.lane_code
        distance = _bid_distance(bid)

        history_sufficient = (
            stats.eligible_count >= self._policy.min_lane_history_samples
            and stats.average_price_yuan is not None
        )

        if history_sufficient:
            fb = self._fallback.resolve_fallback(
                sample_id=bid_id,
                lane_code=lane_code,
                province_pair=str(bid.get("province_pair", "UNKNOWN_PROV")),
                observed_toll_per_km=self._observed_toll_per_km(bid, distance),
                historical_mean_rate=stats.average_price_yuan,
                distance_km=distance,
                edition=edition,
            )
            rate_for_slot = stats.average_rate_per_km
            if rate_for_slot is None or not _finite(rate_for_slot):
                rate_for_slot = fb.prior_rate_per_km
            effective = replace(
                fb,
                resolved_scope="lane",
                resolved_key=lane_code,
                prior_rate_per_km=float(rate_for_slot),
                fallback_reason=BASIS_HISTORICAL_LANE_AVERAGE,
            )
            adjudication = BidAdjudication(
                bid_id=bid_id,
                lane_code=lane_code,
                status=BID_STATUS_ISSUED,
                basis_code=BASIS_HISTORICAL_LANE_AVERAGE,
                basis_description=_describe_historical(stats, self._policy),
                used_historical_average=True,
                historical_average_price_yuan=stats.average_price_yuan,
                historical_sample_count=stats.eligible_count,
                cold_start={
                    "resolved_scope": fb.resolved_scope,
                    "resolved_key": fb.resolved_key,
                    "detail_reason": fb.fallback_reason,
                    "prior_rate_per_km": fb.prior_rate_per_km,
                    "prior_toll_per_km": fb.prior_toll_per_km,
                    "ood_distance": fb.ood_distance,
                    "ood_rejected": fb.ood_rejected,
                    "raw_confidence": fb.raw_confidence,
                    "calibrated_confidence": fb.calibrated_confidence,
                },
                ood_rejected=fb.ood_rejected,
                calibrated_confidence=fb.calibrated_confidence,
            )
            return AdjudicationOutcome(adjudication=adjudication, effective_fallback=effective)

        # Insufficient history -> cold-start adjudication gate.
        if not self._policy.cold_start_enabled:
            adjudication = BidAdjudication(
                bid_id=bid_id,
                lane_code=lane_code,
                status=BID_STATUS_DENIED,
                basis_code=BASIS_DENIED_NO_BASIS,
                basis_description=(
                    f"线路 {lane_code} 合格历史价仅 {stats.eligible_count} 单，低于阈值 "
                    f"{self._policy.min_lane_history_samples}；本批策略已关闭冷启依据"
                    f"（cold_start_enabled=false），该单不得出帧，其余报价照常装配。"
                ),
                used_historical_average=False,
                historical_average_price_yuan=stats.average_price_yuan,
                historical_sample_count=stats.eligible_count,
                cold_start={},
                ood_rejected=False,
                calibrated_confidence=None,
            )
            return AdjudicationOutcome(adjudication=adjudication, effective_fallback=None)

        fb = self._fallback.resolve_fallback(
            sample_id=bid_id,
            lane_code=lane_code,
            province_pair=str(bid.get("province_pair", "UNKNOWN_PROV")),
            observed_toll_per_km=self._observed_toll_per_km(bid, distance),
            historical_mean_rate=stats.average_price_yuan if stats.eligible_count > 0 else None,
            distance_km=distance,
            edition=edition,
        )
        basis_code = _SCOPE_BASIS_CODE.get(fb.resolved_scope, BASIS_COLD_GLOBAL)
        if fb.ood_rejected:
            basis_code = f"{basis_code}_OOD_REJECTED"
        adjudication = BidAdjudication(
            bid_id=bid_id,
            lane_code=lane_code,
            status=BID_STATUS_ISSUED,
            basis_code=basis_code,
            basis_description=_describe_cold(stats, fb),
            used_historical_average=False,
            historical_average_price_yuan=stats.average_price_yuan,
            historical_sample_count=stats.eligible_count,
            cold_start=fb.to_dict(),
            ood_rejected=fb.ood_rejected,
            calibrated_confidence=fb.calibrated_confidence,
        )
        return AdjudicationOutcome(adjudication=adjudication, effective_fallback=fb)

    @staticmethod
    def _observed_toll_per_km(bid: dict[str, Any], distance: float | None) -> float | None:
        try:
            toll = bid.get("estimated_toll_yuan")
            if toll is None or toll == "" or distance is None:
                return None
            toll_num = float(toll)
            if toll_num <= 0.0:
                return None
            return toll_num / distance
        except (TypeError, ValueError):
            return None


def _finite(value: float) -> bool:
    import math

    return isinstance(value, (int, float)) and math.isfinite(float(value))
