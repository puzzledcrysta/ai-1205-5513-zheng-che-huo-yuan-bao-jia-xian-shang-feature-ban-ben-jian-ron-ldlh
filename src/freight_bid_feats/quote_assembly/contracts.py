"""Contracts for batch truckload quote assembly driven by settlement evidence.

The subsystem sits above ``bid_feature_assembler`` and turns a batch of bid
requests plus a settlement/withdrawal evidence feed into one model-ready
feature frame and one deterministic, idempotent assembly receipt (回执).

Temporal rules (see docs/SPEC.md §4):

* Historical lane average only counts **completed** waybills of the **same
  lane** whose completion time is strictly before the batch quote instant.
* A settlement withdrawn by a withdrawal record visible before frame
  production (``as_of_utc``) is removed from the price pool for the whole
  batch; it never leaks into the average or the feature.
* When the eligible lane history is insufficient, each affected bid is
  adjudicated against the hierarchical cold-start basis and the receipt
  states the exact basis (machine code + human-readable reason).
* The same batch with the same evidence shares one idempotency key: concurrent
  retries replay the identical receipt and the lineage ledger is written once.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Decision / status codes
# ---------------------------------------------------------------------------

# Per-bid receipt lifecycle status.
BID_STATUS_ISSUED = "FRAME_ISSUED"
BID_STATUS_DENIED = "FRAME_DENIED"
BID_STATUS_FAILED = "BID_PROCESSING_FAILED"

# Batch receipt overall status.
BATCH_STATUS_ISSUED = "BATCH_RECEIPT_ISSUED"
BATCH_STATUS_PARTIAL = "BATCH_RECEIPT_PARTIAL"
BATCH_STATUS_EMPTY = "BATCH_RECEIPT_EMPTY"
BATCH_STATUS_FAILED = "BATCH_RECEIPT_FAILED"

# Basis codes explaining which price basis populated ``lane_prior_rate``.
BASIS_HISTORICAL_LANE_AVERAGE = "HISTORICAL_LANE_AVERAGE"
BASIS_COLD_LANE_PRIOR = "COLD_START_LANE_PRIOR"
BASIS_COLD_PROVINCE_PAIR = "COLD_START_PROVINCE_PAIR"
BASIS_COLD_GLOBAL = "COLD_START_GLOBAL"
BASIS_DENIED_NO_BASIS = "COLD_START_DENIED_NO_BASIS"

# Evidence exclusion reason codes (surfaced in receipt counters / audit).
EXCLUDE_WITHDRAWN = "withdrawn_before_frame"
EXCLUDE_UNCOMPLETED = "waybill_not_completed"
EXCLUDE_COMPLETION_AFTER_QUOTE = "completed_at_or_after_quote"
EXCLUDE_MISSING_COMPLETION_TS = "missing_completion_timestamp"
EXCLUDE_INVALID_PRICE = "invalid_settled_price"
EXCLUDE_OTHER_LANE = "other_lane"
WITHDRAWAL_NOT_VISIBLE_YET = "withdrawal_arrives_after_frame"
ORPHAN_WITHDRAWAL = "withdrawal_without_matching_settlement"

# Canonical completed / non-completed settlement status vocabularies.
COMPLETED_STATUSES = frozenset(
    {
        "completed",
        "complete",
        "settled",
        "settlement_completed",
        "closed",
        "finished",
        "done",
        "delivered",
        "已完结",
        "完结",
        "已完成",
        "完成",
        "已结算",
        "结算完成",
        "已结清",
    }
)
NON_COMPLETED_STATUSES = frozenset(
    {
        "in_transit",
        "intransit",
        "on_route",
        "running",
        "en_route",
        "pending",
        "waiting",
        "settling",
        "unsettled",
        "cancelled",
        "canceled",
        "withdrawn",
        "revoked",
        "draft",
        "open",
        "运输中",
        "在途",
        "进行中",
        "待结算",
        "结算中",
        "未完结",
        "已取消",
        "已撤回",
        "已撤销",
    }
)


@dataclass(frozen=True)
class SettlementWaybill:
    """One historical settled waybill (运单结算证据) used for lane pricing."""

    settlement_id: str
    lane_code: str
    status: str
    completed_at_utc: str | None
    settled_amount_yuan: float | None
    distance_km: float | None
    is_completed_flag: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "settlement_id": self.settlement_id,
            "lane_code": self.lane_code,
            "status": self.status,
            "completed_at_utc": self.completed_at_utc,
            "settled_amount_yuan": self.settled_amount_yuan,
            "distance_km": self.distance_km,
            "is_completed_flag": self.is_completed_flag,
        }


@dataclass(frozen=True)
class SettlementWithdrawal:
    """A late settlement withdrawal/revocation record (结算撤回记录)."""

    withdrawal_id: str
    settlement_id: str
    withdrawn_at_utc: str
    reason: str = ""
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.withdrawal_id,
            "settlement_id": self.settlement_id,
            "withdrawn_at_utc": self.withdrawn_at_utc,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LanePriceStats:
    """Filtered lane historical-average statistics and exclusion audit."""

    lane_code: str
    quote_cutoff_utc: str
    frame_as_of_utc: str
    eligible_count: int
    average_price_yuan: float | None
    average_rate_per_km: float | None
    reference_distance_km: float | None
    rate_basis: str
    eligible_settlement_ids: tuple[str, ...]
    applied_withdrawal_ids: tuple[str, ...]
    withdrawn_excluded_count: int
    uncompleted_excluded_count: int
    future_completion_excluded_count: int
    missing_ts_excluded_count: int
    invalid_price_excluded_count: int
    other_lane_count: int = 0
    withdrawals_not_visible_count: int = 0
    orphan_withdrawal_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_code": self.lane_code,
            "quote_cutoff_utc": self.quote_cutoff_utc,
            "frame_as_of_utc": self.frame_as_of_utc,
            "eligible_count": self.eligible_count,
            "historical_average_price_yuan": self.average_price_yuan,
            "historical_average_rate_per_km": self.average_rate_per_km,
            "reference_distance_km": self.reference_distance_km,
            "rate_basis": self.rate_basis,
            "eligible_settlement_ids": list(self.eligible_settlement_ids),
            "applied_withdrawal_ids": list(self.applied_withdrawal_ids),
            "withdrawn_excluded_count": self.withdrawn_excluded_count,
            "uncompleted_excluded_count": self.uncompleted_excluded_count,
            "future_completion_excluded_count": self.future_completion_excluded_count,
            "missing_completion_ts_excluded_count": self.missing_ts_excluded_count,
            "invalid_price_excluded_count": self.invalid_price_excluded_count,
            "other_lane_count": self.other_lane_count,
            "withdrawals_not_visible_count": self.withdrawals_not_visible_count,
            "orphan_withdrawal_count": self.orphan_withdrawal_count,
        }


@dataclass(frozen=True)
class QuoteAdjudicationPolicy:
    """Policy thresholds for historical sufficiency and cold-start admission."""

    min_lane_history_samples: int = 1
    cold_start_enabled: bool = True
    allow_synthetic_global: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_lane_history_samples": self.min_lane_history_samples,
            "cold_start_enabled": self.cold_start_enabled,
            "allow_synthetic_global": self.allow_synthetic_global,
        }


@dataclass(frozen=True)
class BidAdjudication:
    """Per-bid adjudication verdict with the exact feature basis."""

    bid_id: str
    lane_code: str
    status: str
    basis_code: str
    basis_description: str
    used_historical_average: bool
    historical_average_price_yuan: float | None
    historical_sample_count: int
    cold_start: dict[str, Any]
    ood_rejected: bool
    calibrated_confidence: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bid_id": self.bid_id,
            "lane_code": self.lane_code,
            "status": self.status,
            "basis_code": self.basis_code,
            "basis_description": self.basis_description,
            "used_historical_average": self.used_historical_average,
            "historical_average_price_yuan": self.historical_average_price_yuan,
            "historical_sample_count": self.historical_sample_count,
            "cold_start": self.cold_start,
            "ood_rejected": self.ood_rejected,
            "calibrated_confidence": self.calibrated_confidence,
        }
