"""SQLite WAL idempotency ledger for quote batch receipts.

One row per ``idempotency_key`` stores the frozen receipt JSON.  The first
writer inserts the receipt row and the feature-frame lineage row inside a
single ``BEGIN IMMEDIATE`` transaction, so concurrent retries with the same
evidence either win the insert or replay the stored receipt — the lineage
台账 can never double-post.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from freight_bid_feats.bid_feature_assembler.contracts import AssembledBidFrame
from freight_bid_feats.core.freight_store import FreightDomainError, FreightSqliteStorage
from freight_bid_feats.haul_feat_journal.lineage_ledger import HaulLineageLedger


def _now_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class QuoteBatchReceiptLedger:
    """Persists deterministic batch receipts keyed by idempotency key."""

    def __init__(self, storage: FreightSqliteStorage, lineage: HaulLineageLedger | None = None) -> None:
        self._storage = storage
        self._lineage = lineage or HaulLineageLedger(storage)
        self._ensure_table()

    def _ensure_table(self) -> None:
        with self._storage.write_tx() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quote_batch_receipts (
                    idempotency_key TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    evidence_digest TEXT NOT NULL,
                    frame_digest TEXT NOT NULL,
                    journal_audit_id INTEGER,
                    receipt_status TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_quote_batch_receipts_batch "
                "ON quote_batch_receipts(batch_id)"
            )

    def fetch_receipt(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._storage.read_conn() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM quote_batch_receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(str(row["receipt_json"]))

    def fetch_record(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._storage.read_conn() as conn:
            row = conn.execute(
                "SELECT idempotency_key, batch_id, evidence_digest, frame_digest, "
                "journal_audit_id, receipt_status, receipt_json, created_at_utc "
                "FROM quote_batch_receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

    def store_once(
        self,
        *,
        idempotency_key: str,
        evidence_digest: str,
        batch_id: str,
        receipt: dict[str, Any],
        frame: AssembledBidFrame,
    ) -> tuple[dict[str, Any], bool]:
        """Insert receipt + journal frame atomically.

        Returns ``(receipt_dict, created)``.  On a concurrent/late duplicate
        the stored receipt is returned with ``created=False``.  A reused key
        carrying different evidence raises ``IDEMPOTENCY_KEY_CONFLICT``.
        """
        created_at = _now_z()
        with self._storage.write_tx() as conn:
            existing = conn.execute(
                "SELECT evidence_digest, receipt_json FROM quote_batch_receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if str(existing["evidence_digest"]) != evidence_digest:
                    raise FreightDomainError(
                        "IDEMPOTENCY_KEY_CONFLICT",
                        "Idempotency key was already used with different settlement evidence",
                        {
                            "idempotency_key": idempotency_key,
                            "existing_evidence_digest": str(existing["evidence_digest"]),
                            "request_evidence_digest": evidence_digest,
                        },
                    )
                return json.loads(str(existing["receipt_json"])), False

            # Same transaction as the receipt claim: exactly one lineage row.
            journal_entry = self._lineage.append_frame_on_conn(conn, frame)
            receipt["journal_entry"] = journal_entry.to_dict()
            receipt["journal_audit_id"] = journal_entry.audit_id
            receipt_json = json.dumps(receipt, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO quote_batch_receipts (
                    idempotency_key, batch_id, evidence_digest, frame_digest,
                    journal_audit_id, receipt_status, receipt_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    batch_id,
                    evidence_digest,
                    frame.frame_digest,
                    journal_entry.audit_id,
                    str(receipt.get("receipt_status", "")),
                    receipt_json,
                    created_at,
                ),
            )
            return receipt, True

    def count_receipts(self) -> int:
        with self._storage.read_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM quote_batch_receipts").fetchone()
        return int(row["cnt"]) if row else 0
