"""A provider event about a payment the ledger does not hold, because it was
flagged and booked nowhere (another currency than the order's, an amount
Viva would not state): nothing to refund or charge back in-app.

``PaymentSettlementService.settle_paid`` leaves such a payment flagged
(``AMOUNT_MISMATCH_FLAG``, and its id in ``UNBOOKED_PAYMENTS_KEY``) with no
CHARGE row. Staff then refund it from the
provider's dashboard, and the provider reports that refund (or a dispute of
it) to us. The receivers answer it with a note on the order and a log line:
raising would make the provider redeliver forever, and booking it would put
the row on the ledger the flag kept it off.
"""

import logging

from order.enum.payment_transaction import PaymentTransactionKind
from order.models.history import OrderHistory
from order.models.order import UNBOOKED_PAYMENTS_KEY, Order
from order.models.payment_transaction import PaymentTransaction

logger = logging.getLogger(__name__)


def payment_left_unbooked(order: Order, payment_id: str) -> bool:
    """Whether the order was flagged for *payment_id* without the ledger
    being given it (``UNBOOKED_PAYMENTS_KEY``), and holds no CHARGE for it."""
    unbooked = (order.metadata or {}).get(UNBOOKED_PAYMENTS_KEY) or []
    if str(payment_id).lower() not in {str(i).lower() for i in unbooked}:
        return False
    return not PaymentTransaction.objects.filter(
        order=order,
        kind=PaymentTransactionKind.CHARGE,
        provider_reference__iexact=str(payment_id),
    ).exists()


def note_event_for_unbooked_payment(
    order: Order, payment_id: str, event: str, reference: str
) -> None:
    """Log and note *event* (what the provider reported) for a payment the
    ledger does not hold, once per *reference*: the refund or dispute id.
    The provider sends several events for one refund (created, updated,
    failed), and redelivers; each is logged, only the first is noted. The
    order keeps its flag."""
    logger.warning(
        "%s for payment %s of order %s, which is not on the ledger: nothing "
        "booked, the order stays flagged",
        event,
        payment_id,
        order.id,
    )
    if OrderHistory.objects.filter(
        order=order,
        change_type="NOTE",
        new_value__unbooked_event_reference=reference,
        new_value__unbooked_event_payment=str(payment_id),
    ).exists():
        return
    OrderHistory.log_note(
        order=order,
        note=(
            f"{event} ({reference}) for payment {payment_id}. That payment "
            "is not on the ledger (it was flagged and never booked), so "
            "nothing was booked for this event either; the order stays "
            "flagged for review."
        ),
        unbooked_event_reference=reference,
        unbooked_event_payment=str(payment_id),
    )
