"""Service aliases for ``freight_bid_feats.quote_batch``."""

from freight_bid_feats.quote_assembly.service import QuoteBatchAssemblyService

# Alternative class names for the same orchestrator.
QuoteBatchService = QuoteBatchAssemblyService
BatchQuoteAssembler = QuoteBatchAssemblyService
QuoteAssemblyService = QuoteBatchAssemblyService
QuoteBatchAssembler = QuoteBatchAssemblyService

__all__ = [
    "QuoteBatchAssemblyService",
    "QuoteBatchService",
    "BatchQuoteAssembler",
    "QuoteAssemblyService",
    "QuoteBatchAssembler",
]
