"""``quote_batch`` compatibility package for the quote batch assembly capability.

Canonical implementation lives in :mod:`freight_bid_feats.quote_assembly`;
this package exposes the same orchestrator under the shorter
``quote_batch`` naming and makes ``freight_bid_feats.quote_batch.service``
importable for callers following the ``<feature>.service`` convention.
"""

from freight_bid_feats.quote_assembly import (
    BidAdjudication,
    LanePriceStats,
    QuoteAdjudicationPolicy,
    QuoteBatchAssemblyService,
    QuoteBatchReceiptLedger,
    SettlementWaybill,
    SettlementWithdrawal,
    build_lane_price_stats,
    build_withdrawal_audit,
    normalize_batch_request,
)
from freight_bid_feats.quote_batch.service import (
    BatchQuoteAssembler,
    QuoteAssemblyService,
    QuoteBatchService,
)

__all__ = [
    "QuoteBatchAssemblyService",
    "QuoteBatchService",
    "BatchQuoteAssembler",
    "QuoteAssemblyService",
    "QuoteBatchReceiptLedger",
    "QuoteAdjudicationPolicy",
    "BidAdjudication",
    "LanePriceStats",
    "SettlementWaybill",
    "SettlementWithdrawal",
    "normalize_batch_request",
    "build_lane_price_stats",
    "build_withdrawal_audit",
]
