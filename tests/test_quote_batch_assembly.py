"""Tests for the settlement-evidence quote batch assembly contract.

Covers the five business guarantees from the task statement:

1. model-ready feature frames carrying the lane historical average;
2. historical average restricted to same-lane, completed, pre-quote waybills;
3. late settlement withdrawals excluded before frame output while the rest of
   the batch is still issued;
4. explicit cold-start adjudication with a receipt stating the basis;
5. concurrent retries with identical evidence return identical receipts and
   the lineage ledger posts exactly once (idempotency).
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from freight_bid_feats import FreightFeatureEngine, QuoteBatchAssemblyService
from freight_bid_feats.core.freight_store import FreightDomainError, FreightSqliteStorage
from freight_bid_feats.quote_assembly import (
    BASIS_COLD_PROVINCE_PAIR,
    BASIS_HISTORICAL_LANE_AVERAGE,
    BATCH_STATUS_PARTIAL,
    BATCH_STATUS_ISSUED,
    BID_STATUS_DENIED,
    SettlementWaybill,
    SettlementWithdrawal,
    build_lane_price_stats,
)
from freight_bid_feats.server import create_server

ROOT_DIR = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT_DIR / "configs" / "freight_runtime.json"

QUOTE_TS = "2026-06-15T08:00:00Z"
AS_OF = "2026-06-15T10:00:00Z"


def make_bid(
    bid_id: str,
    lane: str,
    province: str = "PA-PB",
    *,
    distance: float = 1000.0,
    toll: float = 1000.0,
    tons: float = 24.0,
    axles: int = 6,
    **extra,
) -> dict:
    bid = {
        "bid_id": bid_id,
        "lane_code": lane,
        "province_pair": province,
        "request_ts_utc": QUOTE_TS,
        "schema_version": "v1",
        "distance_km": distance,
        "cargo_tons": tons,
        "axle_count": axles,
        "estimated_toll_yuan": toll,
    }
    bid.update(extra)
    return bid


def make_settlement(
    sid: str,
    lane: str,
    amount: float,
    completed_at: str | None = "2026-06-14T10:00:00Z",
    status: str = "completed",
    distance: float | None = 1000.0,
) -> dict:
    return {
        "settlement_id": sid,
        "lane_code": lane,
        "status": status,
        "completed_at_utc": completed_at,
        "settled_amount_yuan": amount,
        "distance_km": distance,
    }


def make_withdrawal(wid: str, sid: str, at: str = "2026-06-15T09:00:00Z", reason: str = "撤回") -> dict:
    return {
        "withdrawal_id": wid,
        "settlement_id": sid,
        "withdrawn_at_utc": at,
        "reason": reason,
    }


def make_batch(
    bids: list[dict],
    settlements: list[dict] | None = None,
    withdrawals: list[dict] | None = None,
    *,
    batch_id: str = "QB-TEST",
    key: str | None = "key-test-1",
    quote_ts: str = QUOTE_TS,
    as_of: str = AS_OF,
    **extra,
) -> dict:
    payload = {
        "batch_id": batch_id,
        "quote_ts_utc": quote_ts,
        "as_of_utc": as_of,
        "bids": bids,
        "settlements": settlements or [],
        "withdrawals": withdrawals or [],
    }
    if key is not None:
        payload["idempotency_key"] = key
    payload.update(extra)
    return payload


class QuoteBatchTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "quote_batch.sqlite3"
        self.engine = FreightFeatureEngine(db_path=self.db_path, config_path=CONFIG_PATH)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def ledger_counts(self, batch_id: str) -> tuple[int, int]:
        storage = FreightSqliteStorage(self.db_path)
        with storage.read_conn() as conn:
            audit = conn.execute(
                "SELECT COUNT(*) AS c FROM haul_audit_log WHERE request_id = ?", (batch_id,)
            ).fetchone()["c"]
            receipts = conn.execute("SELECT COUNT(*) AS c FROM quote_batch_receipts").fetchone()["c"]
        return int(audit), int(receipts)

    def lane_stats(self, receipt: dict, lane: str) -> dict:
        for stats in receipt["lane_price_stats"]:
            if stats["lane_code"] == lane:
                return stats
        raise AssertionError(f"lane stats missing for {lane}: {receipt['lane_price_stats']}")

    def bid_receipt(self, receipt: dict, bid_id: str) -> dict:
        for bid in receipt["bid_receipts"]:
            if bid["bid_id"] == bid_id:
                return bid
        raise AssertionError(f"bid receipt missing for {bid_id}")


class TestEvidenceFiltering(QuoteBatchTestBase):
    """Pure filter semantics for the historical lane average."""

    def test_only_same_lane_completed_before_quote_count(self) -> None:
        stats = build_lane_price_stats(
            "L1",
            QUOTE_TS,
            AS_OF,
            settlements=[
                SettlementWaybill("S1", "L1", "completed", "2026-06-14T08:00:00Z", 4000.0, 1000.0),
                SettlementWaybill("S2", "L1", "completed", QUOTE_TS, 4500.0, 1000.0),  # boundary == cutoff
                SettlementWaybill("S3", "L1", "in_transit", "2026-06-14T08:00:00Z", 5000.0, 1000.0),
                SettlementWaybill("S4", "L1", "completed", None, 4000.0, 1000.0),
                SettlementWaybill("S5", "L1", "completed", "2026-06-14T08:00:00Z", -1.0, 1000.0),
                SettlementWaybill("S6", "L1", "completed", "2026-06-14T08:00:00Z", 99999.0, 1000.0),
                SettlementWaybill("S7", "L2", "completed", "2026-06-14T08:00:00Z", 1000.0, 1000.0),
            ],
            withdrawals=[SettlementWithdrawal("W1", "S6", "2026-06-15T09:00:00Z")],
        )
        self.assertEqual(stats.eligible_count, 1)
        self.assertEqual(stats.eligible_settlement_ids, ("S1",))
        self.assertEqual(stats.average_price_yuan, 4000.0)
        self.assertEqual(stats.average_rate_per_km, 4.0)
        self.assertEqual(stats.future_completion_excluded_count, 1)
        self.assertEqual(stats.uncompleted_excluded_count, 1)
        self.assertEqual(stats.missing_ts_excluded_count, 1)
        self.assertEqual(stats.invalid_price_excluded_count, 1)
        self.assertEqual(stats.withdrawn_excluded_count, 1)
        self.assertEqual(stats.other_lane_count, 1)
        self.assertEqual(stats.applied_withdrawal_ids, ("W1",))

    def test_withdrawal_arriving_after_frame_is_not_applied(self) -> None:
        stats = build_lane_price_stats(
            "L1",
            QUOTE_TS,
            "2026-06-15T08:30:00Z",
            settlements=[SettlementWaybill("S6", "L1", "completed", "2026-06-14T08:00:00Z", 99999.0, 1000.0)],
            withdrawals=[SettlementWithdrawal("W1", "S6", "2026-06-15T09:00:00Z")],
        )
        self.assertEqual(stats.eligible_count, 1)
        self.assertEqual(stats.average_price_yuan, 99999.0)
        self.assertEqual(stats.withdrawn_excluded_count, 0)
        self.assertEqual(stats.withdrawals_not_visible_count, 1)
        self.assertEqual(stats.applied_withdrawal_ids, ())

    def test_chinese_status_and_alias_fields_normalize(self) -> None:
        payload = make_batch(
            [make_bid("B1", "CN-LANE", province="CN-PP")],
            settlements=[
                make_settlement("C1", "CN-LANE", 4200.0, status="已完结"),
                make_settlement("C2", "CN-LANE", 4800.0, status="已结算"),
            ],
            key="key-cn-status",
        )
        receipt = self.engine.assemble_quote_batch(payload)
        stats = self.lane_stats(receipt, "CN-LANE")
        self.assertEqual(stats["eligible_count"], 2)
        self.assertEqual(stats["historical_average_price_yuan"], 4500.0)
        bid = self.bid_receipt(receipt, "B1")
        self.assertEqual(bid["basis_code"], BASIS_HISTORICAL_LANE_AVERAGE)


class TestHistoricalAverageInFrame(QuoteBatchTestBase):
    def test_computed_lane_average_populates_feature_slot(self) -> None:
        payload = make_batch(
            [make_bid("B-HIST", "HIST-LANE", province="HIST-PP", distance=1000.0, toll=1000.0)],
            settlements=[
                make_settlement("H1", "HIST-LANE", 4000.0),
                make_settlement("H2", "HIST-LANE", 4500.0),
                make_settlement("H3", "HIST-LANE", 5000.0),
            ],
            key="key-hist-frame",
            batch_id="QB-HIST-FRAME",
        )
        receipt = self.engine.assemble_quote_batch(payload)
        self.assertEqual(receipt["receipt_status"], BATCH_STATUS_ISSUED)
        self.assertEqual(receipt["frame_status_code"], "VALID_FRAME")
        bid = self.bid_receipt(receipt, "B-HIST")
        self.assertTrue(bid["used_historical_average"])
        self.assertEqual(bid["basis_code"], BASIS_HISTORICAL_LANE_AVERAGE)
        self.assertEqual(bid["historical_sample_count"], 3)
        row = bid["feature_row"]
        self.assertEqual(len(row["feature_vector"]), 6)
        self.assertEqual(row["validity_mask"][5], 1)
        self.assertAlmostEqual(row["feature_vector"][5], 4.5, places=6)
        self.assertEqual(row["resolved_scope"], "lane")
        # The model-ready frame is embedded in the receipt and digest is stable.
        self.assertEqual(receipt["frame"]["frame_digest"], receipt["frame_digest"])
        self.assertEqual(len(receipt["frame_digest"]), 64)
        self.assertEqual(receipt["journal_entry"]["frame_digest"], receipt["frame_digest"])
        audit, receipts = self.ledger_counts("QB-HIST-FRAME")
        self.assertEqual((audit, receipts), (1, 1))


class TestWithdrawalBatchIsolation(QuoteBatchTestBase):
    def test_withdrawn_price_excluded_but_other_bids_still_issued(self) -> None:
        payload = make_batch(
            [
                make_bid("B-WD", "WD-LANE", province="WD-PP", distance=1000.0),
                make_bid("B-OK", "OK-LANE", province="OK-PP", distance=800.0, toll=800.0),
            ],
            settlements=[
                make_settlement("W-NORMAL", "WD-LANE", 4000.0, distance=1000.0),
                make_settlement("W-BAD", "WD-LANE", 100000.0, distance=1000.0),
                make_settlement("O-1", "OK-LANE", 3200.0, distance=800.0),
            ],
            withdrawals=[make_withdrawal("W-WD", "W-BAD", at="2026-06-15T09:00:00Z")],
            key="key-wd-isolation",
            batch_id="QB-WD-ISOLATION",
        )
        receipt = self.engine.assemble_quote_batch(payload)

        self.assertEqual(receipt["receipt_status"], BATCH_STATUS_ISSUED)
        self.assertEqual(receipt["counts"]["bid_issued"], 2)
        self.assertEqual(receipt["counts"]["bid_failed"], 0)

        wd_stats = self.lane_stats(receipt, "WD-LANE")
        self.assertEqual(wd_stats["eligible_count"], 1)
        self.assertEqual(wd_stats["historical_average_price_yuan"], 4000.0)
        self.assertEqual(wd_stats["withdrawn_excluded_count"], 1)
        self.assertNotIn("W-BAD", wd_stats["eligible_settlement_ids"])

        wd_bid = self.bid_receipt(receipt, "B-WD")
        self.assertEqual(wd_bid["status"], "FRAME_ISSUED")
        self.assertAlmostEqual(wd_bid["feature_row"]["feature_vector"][5], 4.0, places=6)
        self.assertIn("撤回", wd_bid["basis_description"])

        ok_bid = self.bid_receipt(receipt, "B-OK")
        self.assertEqual(ok_bid["status"], "FRAME_ISSUED")
        self.assertAlmostEqual(ok_bid["feature_row"]["feature_vector"][5], 4.0, places=6)

        # Batch-level withdrawal audit records the late arrival.
        audit = receipt["withdrawal_audit"]
        self.assertEqual(audit["visible_applied_count"], 1)
        self.assertEqual(audit["applied_withdrawal_refs"], ["W-BAD"])

        audit_rows, receipt_rows = self.ledger_counts("QB-WD-ISOLATION")
        self.assertEqual((audit_rows, receipt_rows), (1, 1))

    def test_withdrawal_after_frame_does_not_affect_this_batch(self) -> None:
        payload = make_batch(
            [make_bid("B-LATE", "LATE-WD-LANE", distance=1000.0)],
            settlements=[make_settlement("L-BIG", "LATE-WD-LANE", 12345.0, distance=1000.0)],
            withdrawals=[make_withdrawal("L-WD", "L-BIG", at="2026-06-15T11:00:00Z")],
            as_of="2026-06-15T10:00:00Z",
            key="key-wd-late",
        )
        receipt = self.engine.assemble_quote_batch(payload)
        stats = self.lane_stats(receipt, "LATE-WD-LANE")
        self.assertEqual(stats["eligible_count"], 1)
        self.assertEqual(stats["historical_average_price_yuan"], 12345.0)
        self.assertEqual(receipt["withdrawal_audit"]["not_visible_after_frame_count"], 1)
        bid = self.bid_receipt(receipt, "B-LATE")
        self.assertAlmostEqual(bid["feature_row"]["feature_vector"][5], 12.345, places=5)


class TestColdStartAdjudication(QuoteBatchTestBase):
    def test_insufficient_history_uses_province_pair_basis_with_receipt_reason(self) -> None:
        payload = make_batch(
            [make_bid("B-COLD-PP", "NEW-SH-HZ-77", province="SH-GD", distance=520.0, toll=600.0)],
            settlements=[],
            withdrawals=[],
            key="key-cold-pp",
            batch_id="QB-COLD-PP",
        )
        receipt = self.engine.assemble_quote_batch(payload)
        self.assertEqual(receipt["receipt_status"], BATCH_STATUS_ISSUED)
        bid = self.bid_receipt(receipt, "B-COLD-PP")
        self.assertEqual(bid["status"], "FRAME_ISSUED")
        self.assertEqual(bid["basis_code"], BASIS_COLD_PROVINCE_PAIR)
        self.assertFalse(bid["used_historical_average"])
        self.assertEqual(bid["cold_start"]["resolved_scope"], "province_pair")
        self.assertEqual(bid["cold_start"]["resolved_key"], "SH-GD")
        self.assertAlmostEqual(bid["feature_row"]["feature_vector"][5], 4.4, places=6)
        self.assertEqual(bid["feature_row"]["validity_mask"][5], 1)
        # 回执必须说清依据（机器码 + 中文说明）。
        self.assertIn("冷启", bid["basis_description"])
        self.assertIn("SH-GD", bid["basis_description"])
        self.assertIn("COLD_LANE_TO_PROVINCE_PAIR", bid["basis_description"])
        self.assertEqual(receipt["counts"]["bid_cold_start"], 1)
        self.assertEqual(receipt["frame"]["fallback_count"], 1)

    def test_global_basis_and_ood_rejection_are_explicit(self) -> None:
        payload = make_batch(
            [make_bid("B-OOD", "NEW-XJ-09", province="XJ-QH", distance=3200.0, toll=24000.0)],
            settlements=[make_settlement("X1", "NEW-XJ-09", 18000.0, distance=3200.0)],
            withdrawals=[make_withdrawal("XW", "X1", at="2026-06-15T09:20:00Z")],
            key="key-cold-ood",
        )
        receipt = self.engine.assemble_quote_batch(payload)
        bid = self.bid_receipt(receipt, "B-OOD")
        self.assertTrue(bid["basis_code"].startswith("COLD_START_GLOBAL"))
        self.assertTrue(bid["ood_rejected"])
        self.assertLessEqual(bid["calibrated_confidence"], 0.25 + 1e-9)
        self.assertEqual(bid["cold_start"]["resolved_scope"], "global")
        self.assertTrue(bid["cold_start"]["ood_rejected"])
        self.assertIn("OOD", bid["basis_description"])
        self.assertAlmostEqual(bid["feature_row"]["feature_vector"][5], 4.2, places=6)
        # Frame is still delivered (OOD flags, does not drop the row).
        self.assertEqual(receipt["frame"]["valid_sample_count"], 1)
        self.assertTrue(bid["feature_row"]["ood_rejected"])

    def test_cold_start_disabled_denies_affected_bid_but_others_continue(self) -> None:
        payload = make_batch(
            [
                make_bid("B-DENY", "NO-HIST-LANE", province="SH-GD"),
                make_bid("B-KEEP", "HIST-OK-LANE", province="OTHER-PP"),
            ],
            settlements=[make_settlement("K1", "HIST-OK-LANE", 4000.0, distance=1000.0)],
            key="key-deny-policy",
            batch_id="QB-DENY-POLICY",
            cold_start_enabled=False,
        )
        receipt = self.engine.assemble_quote_batch(payload)
        self.assertEqual(receipt["receipt_status"], BATCH_STATUS_PARTIAL)
        self.assertEqual(receipt["counts"]["bid_denied"], 1)
        self.assertEqual(receipt["counts"]["bid_issued"], 1)
        denied = self.bid_receipt(receipt, "B-DENY")
        self.assertEqual(denied["status"], BID_STATUS_DENIED)
        self.assertEqual(denied["basis_code"], "COLD_START_DENIED_NO_BASIS")
        self.assertIsNone(denied["feature_row"])
        kept = self.bid_receipt(receipt, "B-KEEP")
        self.assertEqual(kept["status"], "FRAME_ISSUED")
        self.assertEqual(kept["basis_code"], BASIS_HISTORICAL_LANE_AVERAGE)
        # Only the issuable bid reaches the frame.
        self.assertEqual(receipt["frame"]["valid_sample_count"], 1)
        frame_ids = [r["sample_id"] for r in receipt["frame"]["rows"] if not r["is_padding"]]
        self.assertEqual(frame_ids, ["B-KEEP"])
        audit, receipts = self.ledger_counts("QB-DENY-POLICY")
        self.assertEqual((audit, receipts), (1, 1))

    def test_malformed_single_bid_isolated_from_batch(self) -> None:
        bad = make_bid("B-BAD", "BAD-LANE", distance="not-a-number")  # type: ignore[arg-type]
        payload = make_batch(
            [bad, make_bid("B-GOOD", "GOOD-LANE")],
            settlements=[make_settlement("G1", "GOOD-LANE", 4000.0)],
            key="key-bad-bid",
            batch_id="QB-BAD-BID",
        )
        receipt = self.engine.assemble_quote_batch(payload)
        self.assertEqual(receipt["receipt_status"], BATCH_STATUS_PARTIAL)
        self.assertEqual(receipt["counts"]["bid_failed"], 1)
        self.assertEqual(receipt["counts"]["bid_issued"], 1)
        bad_receipt = self.bid_receipt(receipt, "B-BAD")
        self.assertEqual(bad_receipt["status"], "BID_PROCESSING_FAILED")
        self.assertTrue(bad_receipt["error_code"])
        good = self.bid_receipt(receipt, "B-GOOD")
        self.assertEqual(good["status"], "FRAME_ISSUED")
        self.assertEqual(receipt["frame"]["valid_sample_count"], 1)

    def test_empty_batch_returns_safe_empty_receipt(self) -> None:
        payload = make_batch([], key="key-empty", batch_id="QB-EMPTY-BATCH")
        receipt = self.engine.assemble_quote_batch(payload)
        self.assertEqual(receipt["receipt_status"], "BATCH_RECEIPT_EMPTY")
        self.assertEqual(receipt["frame_status_code"], "EMPTY_BATCH")
        self.assertEqual(receipt["frame"]["rows"], [])
        audit, receipts = self.ledger_counts("QB-EMPTY-BATCH")
        self.assertEqual((audit, receipts), (1, 1))


class TestIdempotentConcurrentRetry(QuoteBatchTestBase):
    def test_concurrent_same_evidence_returns_identical_receipt_and_one_ledger_row(self) -> None:
        payload = make_batch(
            [
                make_bid("B-C1", "CONC-LANE", province="CONC-PP", distance=1200.0, toll=1300.0),
                make_bid("B-C2", "CONC-LANE", province="CONC-PP", distance=1200.0, toll=1250.0),
            ],
            settlements=[
                make_settlement("C1", "CONC-LANE", 5400.0, distance=1200.0),
                make_settlement("C2", "CONC-LANE", 5520.0, distance=1200.0),
                make_settlement("C3", "CONC-LANE", 5280.0, distance=1200.0),
            ],
            withdrawals=[make_withdrawal("CW", "C3", at="2026-06-15T09:15:00Z")],
            key="concurrency-key-evidence-v1",
            batch_id="QB-CONCURRENT",
        )
        # Remove the withdrawn price from expectation: eligible C1/C2 mean = 5460 -> 4.55/km.
        barrier = threading.Barrier(12)

        def call(_idx: int) -> dict:
            barrier.wait()
            return self.engine.assemble_quote_batch(payload)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(call, range(12)))

        first = results[0]
        for idx, result in enumerate(results[1:], start=1):
            self.assertEqual(
                result,
                first,
                msg=f"concurrent retry #{idx} receipt diverged",
            )
        self.assertEqual(len({json.dumps(r, sort_keys=True, ensure_ascii=False) for r in results}), 1)
        self.assertEqual(first["journal_entry"]["request_id"], "QB-CONCURRENT")
        audit, receipts = self.ledger_counts("QB-CONCURRENT")
        self.assertEqual(audit, 1, "haul_audit_log must contain exactly one frame row")
        self.assertEqual(receipts, 1, "quote_batch_receipts must contain exactly one receipt")
        self.assertEqual(len({r["journal_entry"]["audit_id"] for r in results}), 1)
        self.assertEqual(len({r["frame_digest"] for r in results}), 1)

        # A sequential retry after the burst replays the same receipt and posts nothing.
        replay = self.engine.assemble_quote_batch(dict(payload))
        self.assertEqual(replay, first)
        audit, receipts = self.ledger_counts("QB-CONCURRENT")
        self.assertEqual((audit, receipts), (1, 1))

    def test_concurrent_without_key_or_clock_still_dedupes_by_evidence(self) -> None:
        # No explicit idempotency key and no as_of clock: identity must be
        # derived from the raw evidence so concurrent retries still converge.
        raw_payload = {
            "batch_id": "QB-CONC-NOCLOCK",
            "quote_ts_utc": QUOTE_TS,
            "bids": [make_bid("B-NC", "NC-LANE", distance=900.0, toll=900.0)],
            "settlements": [make_settlement("NC1", "NC-LANE", 3600.0, distance=900.0)],
            "withdrawals": [],
        }
        barrier = threading.Barrier(16)

        def call(_idx: int) -> dict:
            barrier.wait()
            return self.engine.assemble_quote_batch(dict(raw_payload))

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(call, range(16)))
        self.assertEqual(len({json.dumps(r, sort_keys=True, ensure_ascii=False) for r in results}), 1)
        self.assertEqual(results[0]["counts"]["bid_issued"], 1)
        audit, receipts = self.ledger_counts("QB-CONC-NOCLOCK")
        self.assertEqual((audit, receipts), (1, 1))

    def test_same_key_different_evidence_conflicts(self) -> None:
        first = make_batch(
            [make_bid("B-K1", "KEY-LANE")],
            settlements=[make_settlement("K1", "KEY-LANE", 4000.0)],
            key="shared-key",
            batch_id="QB-KEY-A",
        )
        self.engine.assemble_quote_batch(first)
        divergent = make_batch(
            [make_bid("B-K2", "OTHER-LANE")],
            settlements=[make_settlement("K2", "OTHER-LANE", 9000.0)],
            key="shared-key",
            batch_id="QB-KEY-B",
        )
        with self.assertRaises(FreightDomainError) as ctx:
            self.engine.assemble_quote_batch(divergent)
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_KEY_CONFLICT")
        audit, receipts = self.ledger_counts("QB-KEY-A")
        self.assertEqual((audit, receipts), (1, 1))

    def test_distinct_evidence_without_key_gets_distinct_receipts(self) -> None:
        p1 = make_batch([make_bid("B-D1", "D-LANE")], settlements=[make_settlement("D1", "D-LANE", 4000.0)], key=None, batch_id="QB-D1")
        p2 = make_batch([make_bid("B-D2", "E-LANE")], settlements=[make_settlement("E1", "E-LANE", 4000.0)], key=None, batch_id="QB-D2")
        r1 = self.engine.assemble_quote_batch(p1)
        r2 = self.engine.assemble_quote_batch(p2)
        self.assertNotEqual(r1["idempotency_key"], r2["idempotency_key"])
        self.assertNotEqual(r1["frame_digest"], r2["frame_digest"])
        audit, receipts = self.ledger_counts_any()
        self.assertEqual(audit, 2)
        self.assertEqual(receipts, 2)

    def ledger_counts_any(self) -> tuple[int, int]:
        storage = FreightSqliteStorage(self.db_path)
        with storage.read_conn() as conn:
            audit = conn.execute("SELECT COUNT(*) AS c FROM haul_audit_log").fetchone()["c"]
            receipts = conn.execute("SELECT COUNT(*) AS c FROM quote_batch_receipts").fetchone()["c"]
        return int(audit), int(receipts)

    def test_replay_survives_engine_reopen(self) -> None:
        payload = make_batch(
            [make_bid("B-PERSIST", "PERSIST-LANE")],
            settlements=[make_settlement("P1", "PERSIST-LANE", 4500.0)],
            key="key-persist-reopen",
            batch_id="QB-PERSIST",
        )
        first = self.engine.assemble_quote_batch(payload)
        reopened = FreightFeatureEngine(db_path=self.db_path, config_path=CONFIG_PATH)
        second = reopened.assemble_quote_batch(dict(payload))
        self.assertEqual(second, first)
        audit, receipts = self.ledger_counts("QB-PERSIST")
        self.assertEqual((audit, receipts), (1, 1))


class TestQuoteBatchHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "http_quote.sqlite3"
        self.daemon = create_server(host="127.0.0.1", port=0, db_path=self.db_path, config_path=CONFIG_PATH)
        self.port = self.daemon.server_address[1]
        self.thread = threading.Thread(target=self.daemon.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.daemon.shutdown()
        self.daemon.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def _post(self, payload: dict, header_key: str | None = None) -> tuple[int, dict]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if header_key:
            headers["Idempotency-Key"] = header_key
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/quotes/batch",
            data=body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_route_catalog_lists_quote_batch_endpoint(self) -> None:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/routes", timeout=5) as resp:
            routes = json.loads(resp.read().decode("utf-8"))["routes"]
        paths = {r["path"] for r in routes}
        self.assertIn("/v1/quotes/batch", paths)
        self.assertGreaterEqual(len(routes), 9)

    def test_http_concurrent_retries_with_idempotency_header(self) -> None:
        payload = make_batch(
            [make_bid("B-HTTP", "HTTP-LANE", distance=1000.0)],
            settlements=[make_settlement("H1", "HTTP-LANE", 4500.0)],
            key=None,  # key comes from the Idempotency-Key header
            batch_id="QB-HTTP-CONC",
        )
        barrier = threading.Barrier(10)

        def call(_idx: int) -> tuple[int, dict]:
            barrier.wait()
            return self._post(payload, header_key="http-concurrency-key-1")

        with ThreadPoolExecutor(max_workers=10) as pool:
            responses = list(pool.map(call, range(10)))
        self.assertTrue(all(status == 200 for status, _ in responses))
        receipts = [body for _, body in responses]
        first = receipts[0]
        for other in receipts[1:]:
            self.assertEqual(other, first)
        self.assertEqual(first["idempotency_key"], "http-concurrency-key-1")
        self.assertAlmostEqual(first["bid_receipts"][0]["feature_row"]["feature_vector"][5], 4.5, places=6)

        storage = FreightSqliteStorage(self.db_path)
        with storage.read_conn() as conn:
            audit = conn.execute(
                "SELECT COUNT(*) AS c FROM haul_audit_log WHERE request_id = ?", ("QB-HTTP-CONC",)
            ).fetchone()["c"]
            receipt_rows = conn.execute("SELECT COUNT(*) AS c FROM quote_batch_receipts").fetchone()["c"]
        self.assertEqual(int(audit), 1)
        self.assertEqual(int(receipt_rows), 1)

    def test_cli_quote_batch_sample_is_idempotent_across_process_runs(self) -> None:
        db_file = Path(self.tmp.name) / "cli_quote.sqlite3"
        env = {"PYTHONPATH": str(ROOT_DIR / "src"), "PATH": "/usr/bin:/bin"}
        cmd = [sys.executable, "-m", "freight_bid_feats.cli", "--db-path", str(db_file), "quote-batch"]
        runs = []
        for _ in range(2):
            proc = subprocess.run(cmd, cwd=str(ROOT_DIR), env=env, capture_output=True, text=True, check=True)
            runs.append(json.loads(proc.stdout))
        first, second = runs
        self.assertEqual(first["mode"], "quote-batch")
        r1, r2 = first["receipt"], second["receipt"]
        self.assertEqual(r1["receipt_status"], BATCH_STATUS_ISSUED)
        self.assertEqual(r1["counts"]["bid_historical_average"], 2)
        self.assertEqual(r1["counts"]["bid_cold_start"], 2)
        sz = self._find_bid(r1, "QB-BID-SZ-01")
        self.assertAlmostEqual(sz["feature_row"]["feature_vector"][5], 4.647887, places=5)
        # Cross-process retry with the same embedded key replays byte-semantically equal receipt.
        self.assertEqual(r2, r1)
        self.assertEqual(first["journal_summary"]["total_frames"], 1)
        self.assertEqual(second["journal_summary"]["total_frames"], 1)

    @staticmethod
    def _find_bid(receipt: dict, bid_id: str) -> dict:
        for bid in receipt["bid_receipts"]:
            if bid["bid_id"] == bid_id:
                return bid
        raise AssertionError(bid_id)


class TestPublicImportSurface(unittest.TestCase):
    def test_top_level_and_alias_imports(self) -> None:
        from freight_bid_feats.quote_batch import (
            BatchQuoteAssembler,
            QuoteBatchService,
            QuoteAssemblyService,
        )
        from freight_bid_feats.quote_batch.service import (
            QuoteBatchService as ServiceFromSubmodule,
        )
        from freight_bid_feats.quote_batch_assembly import QuoteBatchAssembler

        self.assertIs(QuoteBatchService, QuoteBatchAssemblyService)
        self.assertIs(BatchQuoteAssembler, QuoteBatchAssemblyService)
        self.assertIs(QuoteAssemblyService, QuoteBatchAssemblyService)
        self.assertIs(ServiceFromSubmodule, QuoteBatchAssemblyService)
        self.assertIs(QuoteBatchAssembler, QuoteBatchAssemblyService)
        from freight_bid_feats.quote_assembly.service import QuoteBatchAssemblyService as Canonical

        self.assertIs(Canonical, QuoteBatchAssemblyService)


if __name__ == "__main__":
    unittest.main()
