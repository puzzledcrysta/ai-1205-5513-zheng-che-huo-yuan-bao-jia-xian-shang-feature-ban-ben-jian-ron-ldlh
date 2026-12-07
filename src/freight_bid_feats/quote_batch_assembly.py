"""Compatibility alias module for the quote batch assembly subsystem.

Canonical implementation: :mod:`freight_bid_feats.quote_assembly`.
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

# Alternative class names used by callers describing the same orchestrator.
QuoteBatchAssembler = QuoteBatchAssemblyService
BatchQuoteAssembler = QuoteBatchAssemblyService
QuoteAssemblyService = QuoteBatchAssemblyService
QuoteBatchService = QuoteBatchAssemblyService

__all__ = [
    "QuoteBatchAssemblyService",
    "QuoteBatchAssembler",
    "BatchQuoteAssembler",
    "QuoteAssemblyService",
    "QuoteBatchService",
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
