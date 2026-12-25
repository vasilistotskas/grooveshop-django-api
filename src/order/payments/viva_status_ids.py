"""What Viva's transaction status and type ids mean: the values of its two
response-code tables this system decides on
(developer.viva.com/integration-reference/response-codes/).
"""

from order.enum.dispute import DisputeReading

#: Viva ``StatusId`` of a transaction that completed successfully. A
#: refund is a transaction of its own and carries this status too; ``R``
#: ("fully or partially refunded") belongs to the ORIGINAL payment.
VIVA_STATUS_FINISHED = "F"

#: ``StatusId`` of a transaction that ended in error: a declined card, or a
#: refund Viva could not make.
VIVA_STATUS_ERROR = "E"

#: ``TransactionTypeId`` values that hand money back to the payer: every
#: row of Viva's table named Refund or Void
#: (developer.viva.com/integration-reference/response-codes/,
#: "TransactionTypeId parameter"). The "Refund Claimed" rows (13, 46, 83,
#: 90) are chargebacks, a dispute outcome and not a refund the merchant
#: made, so they are deliberately absent, as is the unreferenced "Card
#: Original Credit" (8).
VIVA_REFUND_TRANSACTION_TYPE_IDS: frozenset[int] = frozenset(
    {4, 7, 11, 17, 18, 21, 24, 26, 28, 30, 35, 37, 39, 41, 45, 49, 51, 53}
    | {55, 57, 59, 61, 63, 65, 67, 71, 73, 75, 77, 79, 82, 84, 85, 86, 87}
    | {89, 91}
)


#: ``TransactionTypeId`` values of a "Refund Claimed" transaction: money a
#: cardholder's bank took back (a chargeback), not a refund the merchant made
#: (developer.viva.com/integration-reference/response-codes/,
#: "TransactionTypeId parameter": 13 Card Refund Claimed, 46 Direct Debit
#: Refund Claimed, 83 Refund Claimed Klarna, 90 Refund Claimed Wero). Viva does
#: not document whether a chargeback reaches us as a Transaction Reversal
#: Created (1797) event, so these are the documented claim types on the event
#: we already receive; the dispute lifecycle is read from the original
#: payment's status instead (``VIVA_DISPUTE_*_STATUS_IDS``).
VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS: frozenset[int] = frozenset(
    {13, 46, 83, 90}
)

#: ``StatusId`` of the ORIGINAL payment while a cardholder disputes it, as
#: Retrieve Transaction reports it (developer.viva.com/integration-reference/
#: response-codes/, StatusId table): ``M`` "cardholder has disputed the
#: transaction", ``MA`` "Dispute Awaiting Response", ``MI`` "Dispute in
#: Progress". ``MS`` (Suspected Dispute) is deliberately not one: nothing has
#: been disputed yet. While a payment is in one of these Viva rejects a
#: merchant refund of it.
VIVA_DISPUTE_OPEN_STATUS_IDS: frozenset[str] = frozenset({"M", "MA", "MI"})
#: ``ML``: "A disputed transaction has been refunded (Dispute Lost)".
VIVA_DISPUTE_LOST_STATUS_ID = "ML"
#: ``MW``: "Dispute Won".
VIVA_DISPUTE_WON_STATUS_ID = "MW"
#: ``R``: refunded in full or in part. The status of the ORIGINAL payment.
VIVA_STATUS_REFUNDED = "R"
#: What a payment reads as that nobody disputes (any more): a dispute we still
#: hold open has closed without a report of it.
VIVA_UNDISPUTED_STATUS_IDS: frozenset[str] = frozenset(
    {VIVA_STATUS_FINISHED, VIVA_STATUS_REFUNDED}
)


def dispute_reading(status_id: str) -> DisputeReading:
    """What a payment's ``StatusId`` says of a dispute of it."""
    if status_id in VIVA_DISPUTE_OPEN_STATUS_IDS:
        return DisputeReading.OPEN
    if status_id == VIVA_DISPUTE_LOST_STATUS_ID:
        return DisputeReading.LOST
    if status_id == VIVA_DISPUTE_WON_STATUS_ID:
        return DisputeReading.WON
    if status_id in VIVA_UNDISPUTED_STATUS_IDS:
        return DisputeReading.NONE
    return DisputeReading.UNREADABLE


#: ``StatusId`` of a payment that took the money, whatever happened to it
#: since (developer.viva.com/integration-reference/response-codes/,
#: StatusId table): finished, ``R`` refunded in full or in part (the
#: original's status, not the refund's), or disputed at any stage, ``MS``
#: (Suspected Dispute) included.
VIVA_MONEY_TAKEN_STATUS_IDS: frozenset[str] = frozenset(
    {VIVA_STATUS_FINISHED, VIVA_STATUS_REFUNDED, "MS"}
    | VIVA_DISPUTE_OPEN_STATUS_IDS
    | {VIVA_DISPUTE_LOST_STATUS_ID, VIVA_DISPUTE_WON_STATUS_ID}
)
