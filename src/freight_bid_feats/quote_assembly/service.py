"""QuoteBatchAssemblyService — batch quote assembly with settlement evidence.

Orchestration pipeline for one quote batch:

1. Normalize the raw request (tolerant field aliases) and fingerprint the
   canonical settlement evidence.
2. Resolve the schema edition covering the batch quote instant.
3. For every lane, filter the settlement feed into a causal historical
   average (same lane / completed / before quote / visible withdrawals
   applied at frame time).
4. Per bid: bridge features, run the leakage shield, adjudicate whether the
   lane average or the hierarchical cold-start basis populates
   ``lane_prior_rate``, and build the packer input item (or deny/fail the
   single bid without aborting the rest of the batch).
5. Pack one batch-invariant model-ready frame and persist the receipt plus
   the lineage ledger row atomically under the idempotency key.

Concurrent retries carrying identical evidence converge on one stored
receipt and one ledger entry.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Mapping

from freight_bid_feats.bid_feature_assembler.service import BidFeatureAssemblerService
from freight_bid_feats.bid_feature_assembler.contracts import AssemblerInputItem
from freight_bid_feats.cold_lane_fallback.service import ColdLaneFallbackService
from freight_bid_feats.core.freight_store import FreightDomainError, canonical_digest
from freight_bid_feats.haul_schema_registry.service import HaulSchemaRegistryService
from freight_bid_feats.lane_feature_bridge.contracts import LegacyHaulSnapshot
from freight_bid_feats.lane_feature_bridge.service import LaneFeatureBridgeService
from freight_bid_feats.quote_assembly.adjudicator import QuoteBasisAdjudicator
from freight_bid_feats.quote_assembly.contracts import (
    BATCH_STATUS_EMPTY,
    BATCH_STATUS_FAILED,
    BATCH_STATUS_ISSUED,
    BATCH_STATUS_PARTIAL,
    BID_STATUS_FAILED,
    QuoteAdjudicationPolicy,
)
from freight_bid_feats.quote_assembly.evidence import (
    NormalizedBatch,
    build_lane_price_stats,
    build_withdrawal_audit,
    normalize_batch_request,
)
from freight_bid_feats.quote_assembly.receipt_ledger import QuoteBatchReceiptLedger
from freight_bid_feats.trip_leakage_shield.service import TripLeakageShieldService


class QuoteBatchAssemblyService:
    """Assembles a quote batch into a model feature frame + auditable receipt."""

    def __init__(
        self,
        storage: Any,
        registry: Any | None = None,
        bridge: Any | None = None,
        leakage_shield: Any | None = None,
        fallback: Any | None = None,
        assembler: Any | None = None,
        receipt_ledger: QuoteBatchReceiptLedger | None = None,
        policy: QuoteAdjudicationPolicy | None = None,
        clock: Any = None,
    ) -> None:
        self._storage = storage
        # Collaborators may be injected (the engine wires its shared,
        # config-hash-invalidated instances); otherwise build standalone
        # defaults so the service is usable directly with a SQLite path.
        self._registry = registry or HaulSchemaRegistryService(storage)
        self._bridge = bridge or LaneFeatureBridgeService()
        self._leakage_shield = leakage_shield or TripLeakageShieldService(strict_reject_mode=False)
        self._fallback = fallback or ColdLaneFallbackService(storage)
        self._assembler = assembler or BidFeatureAssemblerService()
        self._policy = policy or QuoteAdjudicationPolicy()
        self._clock = clock
        self._receipt_ledger = receipt_ledger or QuoteBatchReceiptLedger(storage)
        self._adjudicator = QuoteBasisAdjudicator(self._fallback, self._policy)
        # In-process per-key serialization aid for same-process concurrency;
        # the SQLite unique key + IMMEDIATE transaction is the cross-thread /
        # cross-process source of truth.
        self._key_locks: dict[str, threading.Lock] = {}
        self._key_locks_guard = threading.Lock()

    # ------------------------------------------------------------------ public

    def assemble_batch(self, request: Mapping[str, Any] | dict[str, Any]) -> dict[str, Any]:
        """Assemble one quote batch; always returns the canonical receipt dict."""
        if not isinstance(request, dict):
            raise FreightDomainError("INVALID_REQUEST", "Quote batch request must be a JSON object")
        # Idempotency identity is a deterministic digest of the client-supplied
        # request/evidence itself, so concurrent retries carrying the same
        # evidence converge even when the server stamps a processing clock.
        identity_digest = canonical_digest(request)
        default_as_of = self._now_utc()
        cmd = normalize_batch_request(request, default_as_of_utc=default_as_of)
        policy = self._policy_for(cmd)
        adjudicator = QuoteBasisAdjudicator(self._fallback, policy)

        evidence_digest = identity_digest
        idem_key = cmd.idempotency_key or f"qb:{identity_digest}"

        # Sequential retry fast path: identical key + identical evidence -> same receipt.
        replayed = self._replay_stored(idem_key, evidence_digest)
        if replayed is not None:
            return replayed

        lock = self._lock_for(idem_key)
        with lock:
            # Double-check after acquiring the per-key lock (a peer thread may
            # have completed while we waited).
            replayed = self._replay_stored(idem_key, evidence_digest)
            if replayed is not None:
                return replayed

            receipt, frame = self._build_receipt(cmd, policy, adjudicator, evidence_digest, idem_key)
            final_receipt, created = self._receipt_ledger.store_once(
                idempotency_key=idem_key,
                evidence_digest=evidence_digest,
                batch_id=cmd.batch_id,
                receipt=receipt,
                frame=frame,
            )
            return final_receipt

    def _replay_stored(self, idem_key: str, evidence_digest: str) -> dict[str, Any] | None:
        """Return the stored receipt for a key, enforcing evidence identity."""
        record = self._receipt_ledger.fetch_record(idem_key)
        if record is None:
            return None
        if str(record["evidence_digest"]) != evidence_digest:
            raise FreightDomainError(
                "IDEMPOTENCY_KEY_CONFLICT",
                "Idempotency key was already used with different settlement evidence",
                {
                    "idempotency_key": idem_key,
                    "existing_evidence_digest": str(record["evidence_digest"]),
                    "request_evidence_digest": evidence_digest,
                },
            )
        return json.loads(str(record["receipt_json"]))

    # Aliases for callers that prefer verb-style naming.
    submit_batch = assemble_batch
    process_batch = assemble_batch

    def fetch_receipt(self, idempotency_key: str) -> dict[str, Any] | None:
        return self._receipt_ledger.fetch_receipt(idempotency_key)

    def receipt_count(self) -> int:
        return self._receipt_ledger.count_receipts()

    # ----------------------------------------------------------------- internal

    def _now_utc(self) -> str:
        if self._clock is not None:
            value = self._clock()
            return value if isinstance(value, str) else value.isoformat().replace("+00:00", "Z")
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def _policy_for(self, cmd: NormalizedBatch) -> QuoteAdjudicationPolicy:
        if (
            cmd.min_lane_history_samples == self._policy.min_lane_history_samples
            and cmd.cold_start_enabled == self._policy.cold_start_enabled
        ):
            return self._policy
        return QuoteAdjudicationPolicy(
            min_lane_history_samples=cmd.min_lane_history_samples,
            cold_start_enabled=cmd.cold_start_enabled,
            allow_synthetic_global=self._policy.allow_synthetic_global,
        )

    def _lock_for(self, key: str) -> threading.Lock:
        with self._key_locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _edition_for(self, cmd: NormalizedBatch) -> Any:
        try:
            return self._registry.edition_at(cmd.quote_ts_utc)
        except FreightDomainError as exc:
            if exc.code == "SCHEMA_WINDOW_MISS":
                return self._registry.current_edition()
            raise

    def _lane_reference_distances(self, cmd: NormalizedBatch) -> dict[str, float | None]:
        refs: dict[str, float | None] = {}
        for bid in cmd.bids:
            lane = str(bid.get("lane_code", "UNKNOWN_LANE"))
            if lane in refs:
                continue
            distance = None
            raw_dist = bid.get("distance_km")
            if raw_dist is not None and raw_dist != "":
                try:
                    candidate = float(raw_dist)
                    if candidate > 0.0:
                        distance = candidate
                except (TypeError, ValueError):
                    distance = None
            refs[lane] = distance
        return refs

    def _build_receipt(
        self,
        cmd: NormalizedBatch,
        policy: QuoteAdjudicationPolicy,
        adjudicator: QuoteBasisAdjudicator,
        evidence_digest: str,
        idem_key: str,
    ) -> tuple[dict[str, Any], Any]:
        edition = self._edition_for(cmd)
        lane_refs = self._lane_reference_distances(cmd)

        # Lane statistics are computed once per lane and shared by every bid
        # on that lane (withdrawal exclusion therefore applies batch-wide).
        lane_stats_map: dict[str, Any] = {}
        for lane, ref_distance in lane_refs.items():
            lane_stats_map[lane] = build_lane_price_stats(
                lane_code=lane,
                quote_cutoff_utc=cmd.quote_ts_utc,
                frame_as_of_utc=cmd.as_of_utc,
                settlements=cmd.settlements,
                withdrawals=cmd.withdrawals,
                reference_distance_km=ref_distance,
            )

        items: list[AssemblerInputItem] = []
        bid_receipts: list[dict[str, Any]] = []
        issued_count = 0
        historical_count = 0
        cold_count = 0
        ood_count = 0
        denied_count = 0
        failed_count = 0

        for bid in cmd.bids:
            bid_id = str(bid.get("bid_id") or bid.get("sample_id") or "")
            lane = str(bid.get("lane_code", "UNKNOWN_LANE"))
            stats = lane_stats_map.get(lane)

            try:
                snap_raw = dict(bid)
                snap_raw["sample_id"] = bid_id
                snap_raw.setdefault("request_ts_utc", cmd.quote_ts_utc)
                snapshot = LegacyHaulSnapshot.from_dict(snap_raw)
                bridged = self._bridge.bridge_one(snapshot, edition)
                leakage = self._leakage_shield.guard_sample(
                    sample_id=bid_id,
                    request_ts_utc=snapshot.request_ts_utc,
                    metadata=snapshot.metadata,
                    historical_events=snapshot.historical_events,
                )
                outcome = adjudicator.adjudicate(bid=bid, stats=stats, edition=edition)

                if outcome.effective_fallback is None:
                    denied_count += 1
                    bid_receipts.append(
                        {
                            **outcome.adjudication.to_dict(),
                            "feature_row": None,
                            "error_code": None,
                            "error_message": None,
                        }
                    )
                    continue

                items.append(
                    AssemblerInputItem(
                        bridged=bridged,
                        leakage=leakage,
                        fallback=outcome.effective_fallback,
                    )
                )
                issued_count += 1
                if outcome.adjudication.used_historical_average:
                    historical_count += 1
                else:
                    cold_count += 1
                if outcome.adjudication.ood_rejected:
                    ood_count += 1
                bid_receipts.append(
                    {
                        **outcome.adjudication.to_dict(),
                        "feature_row": None,  # filled after packing
                        "error_code": None,
                        "error_message": None,
                    }
                )
            except Exception as exc:  # isolate a single bad bid from the batch
                failed_count += 1
                code = getattr(exc, "code", "BID_PROCESSING_ERROR")
                message = getattr(exc, "message", str(exc))
                bid_receipts.append(
                    {
                        "bid_id": bid_id,
                        "lane_code": lane,
                        "status": BID_STATUS_FAILED,
                        "basis_code": "PROCESSING_ERROR",
                        "basis_description": f"该报价单装配失败且已隔离：{code} {message}；同批其余报价照常出帧。",
                        "used_historical_average": False,
                        "historical_average_price_yuan": stats.average_price_yuan if stats else None,
                        "historical_sample_count": stats.eligible_count if stats else 0,
                        "cold_start": {},
                        "ood_rejected": False,
                        "calibrated_confidence": None,
                        "feature_row": None,
                        "error_code": code,
                        "error_message": message,
                    }
                )

        frame = self._assembler.assemble_frame(
            request_id=cmd.batch_id,
            items=items,
            edition=edition,
            pad_to_batch=cmd.pad_to_batch,
        )

        withdrawal_audit = build_withdrawal_audit(
            cmd.settlements, cmd.withdrawals, cmd.as_of_utc
        )

        # Attach packed rows to successful bid receipts by sample_id.
        row_by_sample = {row.sample_id: row.to_dict() for row in frame.rows if not row.is_padding}
        for bid_receipt in bid_receipts:
            if bid_receipt.get("status") == "FRAME_ISSUED":
                bid_receipt["feature_row"] = row_by_sample.get(bid_receipt["bid_id"])

        if not cmd.bids:
            receipt_status = BATCH_STATUS_EMPTY
        elif failed_count > 0 and issued_count == 0:
            receipt_status = BATCH_STATUS_FAILED
        elif failed_count > 0 or denied_count > 0:
            receipt_status = BATCH_STATUS_PARTIAL
        else:
            receipt_status = BATCH_STATUS_ISSUED

        receipt_id = "RCPT-" + canonical_digest(
            {"idempotency_key": idem_key, "batch_id": cmd.batch_id, "frame_digest": frame.frame_digest}
        )[:16]

        receipt: dict[str, Any] = {
            "receipt_id": receipt_id,
            "idempotency_key": idem_key,
            "batch_id": cmd.batch_id,
            "receipt_status": receipt_status,
            "quote_ts_utc": cmd.quote_ts_utc,
            "as_of_utc": cmd.as_of_utc,
            "issued_at_utc": cmd.as_of_utc,
            "edition_id": edition.edition_id,
            "config_hash": edition.config_hash,
            "evidence_digest": evidence_digest,
            "semantic_evidence_digest": cmd.evidence_fingerprint(),
            "frame_digest": frame.frame_digest,
            "frame_status_code": frame.status_code,
            "policy": policy.to_dict(),
            "counts": {
                "bid_total": len(cmd.bids),
                "bid_issued": issued_count,
                "bid_historical_average": historical_count,
                "bid_cold_start": cold_count,
                "bid_ood_rejected": ood_count,
                "bid_denied": denied_count,
                "bid_failed": failed_count,
                "settlements_total": len(cmd.settlements),
                "withdrawals_total": len(cmd.withdrawals),
                "lane_stats": len(lane_stats_map),
                "frame_valid_sample_count": frame.valid_sample_count,
                "frame_all_missing_count": frame.all_missing_count,
                "frame_fallback_count": frame.fallback_count,
                "frame_leakage_rejected_count": frame.leakage_rejected_count,
                "padded_slot_count": frame.padded_slot_count,
            },
            "lane_price_stats": [stats.to_dict() for stats in lane_stats_map.values()],
            "withdrawal_audit": withdrawal_audit,
            "bid_receipts": bid_receipts,
            "frame": frame.to_dict(),
        }
        return receipt, frame

    # Convenience for callers that already hold parsed objects.
    def assemble_normalized(self, cmd: NormalizedBatch) -> dict[str, Any]:
        policy = self._policy_for(cmd)
        adjudicator = QuoteBasisAdjudicator(self._fallback, policy)
        digest = cmd.evidence_fingerprint()
        key = cmd.idempotency_key or cmd.derived_idempotency_key()
        receipt, frame = self._build_receipt(cmd, policy, adjudicator, digest, key)
        final_receipt, _ = self._receipt_ledger.store_once(
            idempotency_key=key,
            evidence_digest=digest,
            batch_id=cmd.batch_id,
            receipt=receipt,
            frame=frame,
        )
        return final_receipt


__all__ = ["QuoteBatchAssemblyService"]
