"""Settlement evidence normalization, point-in-time filtering, and lane averages.

The filter implements the business invariant from the task statement:

* 历史均价只取**本线路**（``lane_code`` 精确相等）在**报价前**（completion
  strictly earlier than the batch quote cutoff）**已完结**的运单；
* 出帧时刻（``as_of_utc``）前到达的结算撤回记录把对应结算价从本批价格池中
  剔除——撤回的价不影响这批结果；撤回到达晚于出帧时刻的，本批仍可见不到；
* 过滤/求均值全部为纯函数，输出确定性统计与证据指纹，供幂等回执复用。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Sequence

from freight_bid_feats.core.freight_store import canonical_digest
from freight_bid_feats.quote_assembly.contracts import (
    COMPLETED_STATUSES,
    NON_COMPLETED_STATUSES,
    LanePriceStats,
    SettlementWaybill,
    SettlementWithdrawal,
)


# Field aliases accepted from upstream evidence feeds (snake_case / camelCase /
# Chinese-adjacent legacy names all normalize to the canonical contract).
SETTLEMENT_ID_KEYS = (
    "settlement_id",
    "settle_id",
    "waybill_id",
    "waybill_no",
    "waybill_code",
    "trip_id",
    "event_id",
    "id",
)
LANE_KEYS = ("lane_code", "lane", "route_code", "line_code", "lane_no")
STATUS_KEYS = ("status", "state", "waybill_status", "settle_status", "order_status")
COMPLETED_AT_KEYS = (
    "completed_at_utc",
    "completed_at",
    "completion_ts_utc",
    "completion_time_utc",
    "complete_ts_utc",
    "finished_at_utc",
    "finish_ts_utc",
    "finished_ts_utc",
    "settled_at_utc",
    "settlement_ts_utc",
    "actual_finish_ts",
    "event_ts_utc",
    "event_ts",
)
AMOUNT_KEYS = (
    "settled_amount_yuan",
    "settlement_amount_yuan",
    "settled_rate_yuan",
    "settled_price_yuan",
    "price_yuan",
    "amount_yuan",
    "freight_yuan",
    "settlement_yuan",
    "rate_yuan",
    "final_price_yuan",
)
DISTANCE_KEYS = ("distance_km", "distance", "lane_distance_km", "trip_distance_km", "distance_km_value")
COMPLETED_FLAG_KEYS = ("is_completed", "completed", "is_finished", "finished")

WITHDRAWAL_ID_KEYS = ("withdrawal_id", "withdraw_id", "revocation_id", "recall_id", "id")
WITHDRAWAL_REF_KEYS = (
    "settlement_id",
    "waybill_id",
    "waybill_no",
    "waybill_code",
    "trip_id",
    "event_id",
    "target_settlement_id",
    "ref_settlement_id",
    "ref_id",
    "related_id",
)
WITHDRAWAL_TS_KEYS = (
    "withdrawn_at_utc",
    "withdrawn_at",
    "withdrawal_ts_utc",
    "withdrawn_ts_utc",
    "revoked_at_utc",
    "arrived_at_utc",
    "arrival_ts_utc",
    "received_at_utc",
    "recorded_at_utc",
    "created_at_utc",
    "event_ts_utc",
    "ts_utc",
)
WITHDRAWAL_REASON_KEYS = ("reason", "note", "memo", "withdraw_reason")

BATCH_ID_KEYS = ("batch_id", "batch_no", "batch_ref", "request_id", "id")
QUOTE_TS_KEYS = ("quote_ts_utc", "quote_time_utc", "quoted_at_utc", "quote_ts", "request_ts_utc")
AS_OF_KEYS = ("as_of_utc", "frame_ts_utc", "assembly_ts_utc", "evidence_as_of_utc", "processed_at_utc", "now_utc")
IDEMPOTENCY_KEY_KEYS = ("idempotency_key", "idempotencyKey", "dedup_key", "retry_key", "request_key")
MIN_SAMPLES_KEYS = (
    "min_lane_history_samples",
    "min_history_samples",
    "min_samples",
    "history_min_samples",
    "min_lane_samples",
)
COLD_START_ENABLED_KEYS = ("cold_start_enabled", "allow_cold_start", "cold_start_allowed", "enable_cold_start")


def _first(raw: dict[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None and raw[key] != "":
            return raw[key]
    return default


def parse_utc_lenient(value: Any) -> datetime | None:
    """Parse ISO-8601 UTC; return None for empty/unparseable input."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_float(value: Any) -> float | None:
    if value is None or value == "" or value == "N/A":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not _finite(num):
        return None
    return num


def _finite(num: float) -> bool:
    import math

    return math.isfinite(num)


def normalize_status(raw_status: Any, completed_flag: bool | None) -> str:
    if completed_flag is False:
        return "not_completed_flag"
    if raw_status is None:
        return ""
    return str(raw_status).strip().lower()


def is_completed_status(status_norm: str, completed_flag: bool | None) -> bool:
    if completed_flag is False:
        return False
    if status_norm in NON_COMPLETED_STATUSES:
        return False
    if status_norm in COMPLETED_STATUSES:
        return True
    # Unknown vocabulary: an explicit completed flag wins; otherwise the
    # presence of a verified completion timestamp is handled by the caller.
    if completed_flag is True:
        return True
    return False


@dataclass(frozen=True)
class NormalizedBatch:
    """Canonicalized batch command used for processing and fingerprinting."""

    batch_id: str
    quote_ts_utc: str
    as_of_utc: str
    idempotency_key: str | None
    min_lane_history_samples: int
    cold_start_enabled: bool
    pad_to_batch: int | None
    bids: tuple[dict[str, Any], ...]
    settlements: tuple[SettlementWaybill, ...]
    withdrawals: tuple[SettlementWithdrawal, ...]
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def evidence_fingerprint(self) -> str:
        """Stable SHA-256 over the canonical semantic evidence payload."""
        payload = {
            "batch_id": self.batch_id,
            "quote_ts_utc": self.quote_ts_utc,
            "as_of_utc": self.as_of_utc,
            "min_lane_history_samples": self.min_lane_history_samples,
            "cold_start_enabled": self.cold_start_enabled,
            "pad_to_batch": self.pad_to_batch,
            "bids": list(self.bids),
            "settlements": [s.to_dict() for s in self.settlements],
            "withdrawals": [w.to_dict() for w in self.withdrawals],
        }
        return canonical_digest(payload)

    def derived_idempotency_key(self) -> str:
        return f"qb:{self.evidence_fingerprint()}"


def parse_settlement(raw: dict[str, Any]) -> SettlementWaybill:
    completed_raw = _first(raw, COMPLETED_AT_KEYS)
    completed_dt = parse_utc_lenient(completed_raw)
    flag_raw = _first(raw, COMPLETED_FLAG_KEYS)
    completed_flag: bool | None = None
    if isinstance(flag_raw, bool):
        completed_flag = flag_raw
    elif flag_raw is not None:
        completed_flag = str(flag_raw).strip().lower() in {"1", "true", "yes", "y", "已完结", "是"}
    return SettlementWaybill(
        settlement_id=str(_first(raw, SETTLEMENT_ID_KEYS, "")),
        lane_code=str(_first(raw, LANE_KEYS, "")).strip(),
        status=str(_first(raw, STATUS_KEYS, "") or ""),
        completed_at_utc=format_utc(completed_dt) if completed_dt is not None else (str(completed_raw) if completed_raw else None),
        settled_amount_yuan=_to_float(_first(raw, AMOUNT_KEYS)),
        distance_km=_to_float(_first(raw, DISTANCE_KEYS)),
        is_completed_flag=completed_flag,
        raw=dict(raw),
    )


def parse_withdrawal(raw: dict[str, Any]) -> SettlementWithdrawal | None:
    ts_raw = _first(raw, WITHDRAWAL_TS_KEYS)
    ts_dt = parse_utc_lenient(ts_raw)
    if ts_dt is None:
        return None
    return SettlementWithdrawal(
        withdrawal_id=str(_first(raw, WITHDRAWAL_ID_KEYS, "")),
        settlement_id=str(_first(raw, WITHDRAWAL_REF_KEYS, "")).strip(),
        withdrawn_at_utc=format_utc(ts_dt),
        reason=str(_first(raw, WITHDRAWAL_REASON_KEYS, "") or ""),
        raw=dict(raw),
    )


def normalize_batch_request(payload: dict[str, Any], *, default_as_of_utc: str) -> NormalizedBatch:
    """Parse and canonicalize a raw quote-batch request dict."""
    if not isinstance(payload, dict):
        raise ValueError("Quote batch request must be a JSON object")

    quote_raw = _first(payload, QUOTE_TS_KEYS)
    quote_dt = parse_utc_lenient(quote_raw)
    if quote_dt is None:
        # Fall back to the earliest bid request timestamp, then to as-of/now.
        bid_ts_candidates = [parse_utc_lenient(b.get("request_ts_utc") or b.get("quote_ts_utc")) for b in payload.get("bids", [])]
        bid_ts_candidates = [dt for dt in bid_ts_candidates if dt is not None]
        quote_dt = min(bid_ts_candidates) if bid_ts_candidates else parse_utc_lenient(default_as_of_utc)
    assert quote_dt is not None

    as_of_raw = _first(payload, AS_OF_KEYS)
    as_of_dt = parse_utc_lenient(as_of_raw) or parse_utc_lenient(default_as_of_utc)
    assert as_of_dt is not None

    batch_id = str(_first(payload, BATCH_ID_KEYS, f"QB-{quote_dt.strftime('%Y%m%d%H%M%S')}"))

    min_samples_raw = _first(payload, MIN_SAMPLES_KEYS)
    try:
        min_samples = max(1, int(min_samples_raw)) if min_samples_raw is not None else 1
    except (TypeError, ValueError):
        min_samples = 1

    cold_raw = _first(payload, COLD_START_ENABLED_KEYS)
    cold_enabled = True if cold_raw is None else (str(cold_raw).strip().lower() not in {"0", "false", "no", "off", "否"})

    pad_raw = payload.get("pad_to_batch")
    pad_to_batch = int(pad_raw) if pad_raw is not None and str(pad_raw).strip() != "" else None

    raw_bids = payload.get("bids") or payload.get("quotes") or payload.get("requests") or []
    if not isinstance(raw_bids, list):
        raise ValueError("Quote batch field 'bids' must be a list")
    bids: list[dict[str, Any]] = []
    for idx, bid in enumerate(raw_bids):
        if not isinstance(bid, dict):
            continue
        normalized_bid = dict(bid)
        normalized_bid.setdefault("bid_id", str(_first(bid, ("bid_id", "quote_id", "order_id", "sample_id", "id"), f"BID-{idx + 1:03d}")))
        if not _first(bid, ("lane_code", "lane", "route_code", "line_code")):
            normalized_bid["lane_code"] = "UNKNOWN_LANE"
        if not _first(bid, ("province_pair", "province", "corridor_pair")):
            normalized_bid["province_pair"] = "UNKNOWN_PROV"
        bid_ts = parse_utc_lenient(_first(bid, ("request_ts_utc", "quote_ts_utc", "bid_ts_utc", "timestamp")))
        normalized_bid["request_ts_utc"] = format_utc(bid_ts) if bid_ts is not None else format_utc(quote_dt)
        bids.append(normalized_bid)

    raw_settlements = payload.get("settlements") or payload.get("waybills") or payload.get("historical_settlements") or []
    settlements = tuple(parse_settlement(item) for item in raw_settlements if isinstance(item, dict))

    raw_withdrawals = payload.get("withdrawals") or payload.get("settlement_withdrawals") or payload.get("revocations") or []
    withdrawals = tuple(
        wd
        for item in raw_withdrawals
        if isinstance(item, dict) and (wd := parse_withdrawal(item)) is not None
    )

    idem = _first(payload, IDEMPOTENCY_KEY_KEYS)
    idempotency_key = str(idem) if idem is not None else None

    return NormalizedBatch(
        batch_id=batch_id,
        quote_ts_utc=format_utc(quote_dt),
        as_of_utc=format_utc(as_of_dt),
        idempotency_key=idempotency_key,
        min_lane_history_samples=min_samples,
        cold_start_enabled=cold_enabled,
        pad_to_batch=pad_to_batch,
        bids=tuple(bids),
        settlements=settlements,
        withdrawals=withdrawals,
        raw=payload,
    )


def visible_withdrawals(
    withdrawals: Sequence[SettlementWithdrawal],
    frame_as_of: datetime,
) -> tuple[set[str], tuple[SettlementWithdrawal, ...], int]:
    """Return withdrawn settlement ids visible by the frame instant.

    Withdrawals arriving at or before ``frame_as_of`` are applied; later ones
    are not visible to this frame and are counted separately.
    """
    applied: set[str] = set()
    applied_records: list[SettlementWithdrawal] = []
    not_visible = 0
    for wd in withdrawals:
        wd_dt = parse_utc_lenient(wd.withdrawn_at_utc)
        if wd_dt is None:
            not_visible += 1
            continue
        if wd_dt <= frame_as_of:
            if wd.settlement_id:
                applied.add(wd.settlement_id)
            applied_records.append(wd)
        else:
            not_visible += 1
    return applied, tuple(applied_records), not_visible


def build_withdrawal_audit(
    settlements: Sequence[SettlementWaybill],
    withdrawals: Sequence[SettlementWithdrawal],
    frame_as_of_utc: str,
) -> dict[str, Any]:
    """Batch-level withdrawal visibility / orphan audit (not lane-scoped)."""
    as_of_dt = parse_utc_lenient(frame_as_of_utc) or datetime.now(timezone.utc)
    known_ids = {s.settlement_id for s in settlements if s.settlement_id}
    applied_records: list[SettlementWithdrawal] = []
    not_visible_records: list[SettlementWithdrawal] = []
    unparseable = 0
    for wd in withdrawals:
        wd_dt = parse_utc_lenient(wd.withdrawn_at_utc)
        if wd_dt is None:
            unparseable += 1
            continue
        if wd_dt <= as_of_dt:
            applied_records.append(wd)
        else:
            not_visible_records.append(wd)
    orphan_ids = sorted({wd.settlement_id for wd in applied_records if wd.settlement_id and wd.settlement_id not in known_ids})
    return {
        "withdrawals_total": len(withdrawals),
        "visible_applied_count": len(applied_records),
        "not_visible_after_frame_count": len(not_visible_records) + unparseable,
        "orphan_reference_ids": orphan_ids,
        "applied_withdrawal_ids": sorted({wd.withdrawal_id for wd in applied_records if wd.withdrawal_id}),
        "applied_withdrawal_refs": sorted({wd.settlement_id for wd in applied_records if wd.settlement_id}),
        "not_visible_withdrawal_ids": sorted({wd.withdrawal_id for wd in not_visible_records if wd.withdrawal_id}),
    }


def build_lane_price_stats(
    lane_code: str,
    quote_cutoff_utc: str,
    frame_as_of_utc: str,
    settlements: Sequence[SettlementWaybill],
    withdrawals: Sequence[SettlementWithdrawal],
    reference_distance_km: float | None = None,
) -> LanePriceStats:
    """Compute the causal lane historical average under the evidence rules."""
    cutoff_dt = parse_utc_lenient(quote_cutoff_utc) or datetime.now(timezone.utc)
    as_of_dt = parse_utc_lenient(frame_as_of_utc) or datetime.now(timezone.utc)
    withdrawn_ids_all, applied_wds_all, _ = visible_withdrawals(withdrawals, as_of_dt)

    settlement_lane = {s.settlement_id: s.lane_code for s in settlements if s.settlement_id}
    lane_settlement_ids = {s.settlement_id for s in settlements if s.lane_code == lane_code and s.settlement_id}

    # Only withdrawals targeting THIS lane's settlements affect its pool.
    lane_applied_wds = [wd for wd in applied_wds_all if wd.settlement_id in lane_settlement_ids]
    lane_withdrawn_refs = {wd.settlement_id for wd in lane_applied_wds}
    lane_withdrawal_ids = tuple(sorted({wd.withdrawal_id for wd in lane_applied_wds if wd.withdrawal_id}))

    # Late (post-frame) withdrawals that target this lane remain invisible.
    lane_not_visible = 0
    for wd in withdrawals:
        wd_dt = parse_utc_lenient(wd.withdrawn_at_utc)
        if wd_dt is None or wd_dt > as_of_dt:
            if settlement_lane.get(wd.settlement_id) == lane_code:
                lane_not_visible += 1

    eligible: list[SettlementWaybill] = []
    withdrawn_excluded = 0
    uncompleted_excluded = 0
    future_excluded = 0
    missing_ts_excluded = 0
    invalid_price_excluded = 0
    other_lane = 0

    for sw in settlements:
        if sw.lane_code != lane_code:
            other_lane += 1
            continue
        if sw.settlement_id and sw.settlement_id in lane_withdrawn_refs:
            withdrawn_excluded += 1
            continue
        status_norm = normalize_status(sw.status, sw.is_completed_flag)
        if not is_completed_status(status_norm, sw.is_completed_flag):
            uncompleted_excluded += 1
            continue
        completed_dt = parse_utc_lenient(sw.completed_at_utc)
        if completed_dt is None:
            missing_ts_excluded += 1
            continue
        # Strict "before quote": equal to cutoff is not before.
        if completed_dt >= cutoff_dt:
            future_excluded += 1
            continue
        if sw.settled_amount_yuan is None or sw.settled_amount_yuan <= 0.0:
            invalid_price_excluded += 1
            continue
        eligible.append(sw)

    prices = [sw.settled_amount_yuan for sw in eligible if sw.settled_amount_yuan is not None]
    avg_price = round(statistics.fmean(prices), 6) if prices else None

    per_km_rates: list[float] = []
    for sw in eligible:
        if sw.distance_km is not None and sw.distance_km > 0.0 and sw.settled_amount_yuan is not None:
            per_km_rates.append(sw.settled_amount_yuan / sw.distance_km)

    rate_basis = "none"
    avg_rate_per_km: float | None = None
    ref_distance = reference_distance_km if (reference_distance_km is not None and reference_distance_km > 0) else None
    if per_km_rates:
        avg_rate_per_km = round(statistics.fmean(per_km_rates), 6)
        rate_basis = "equal_weight_per_waybill_distance"
    elif avg_price is not None and ref_distance is not None:
        avg_rate_per_km = round(avg_price / ref_distance, 6)
        rate_basis = "average_price_over_bid_lane_distance"

    return LanePriceStats(
        lane_code=lane_code,
        quote_cutoff_utc=format_utc(cutoff_dt),
        frame_as_of_utc=format_utc(as_of_dt),
        eligible_count=len(eligible),
        average_price_yuan=avg_price,
        average_rate_per_km=avg_rate_per_km,
        reference_distance_km=ref_distance,
        rate_basis=rate_basis,
        eligible_settlement_ids=tuple(sw.settlement_id for sw in eligible),
        applied_withdrawal_ids=lane_withdrawal_ids,
        withdrawn_excluded_count=withdrawn_excluded,
        uncompleted_excluded_count=uncompleted_excluded,
        future_completion_excluded_count=future_excluded,
        missing_ts_excluded_count=missing_ts_excluded,
        invalid_price_excluded_count=invalid_price_excluded,
        other_lane_count=other_lane,
        withdrawals_not_visible_count=lane_not_visible,
        orphan_withdrawal_count=0,
    )
