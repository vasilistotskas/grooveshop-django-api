from enum import StrEnum


class ReceiptFlag(StrEnum):
    """Why an order that asked for a receipt still has none."""

    DEFERRED = "receipt_deferred"
    FAILED = "receipt_failed"
