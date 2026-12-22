"""Viva Reversal Created events: a refund made at Viva, or a chargeback."""

import logging

from djmoney.money import Money

from order.enum.status import (
    OrderStatus,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments import payment_hold, viva_settlement
from order.payments.disputes import announce_chargeback
from order.payments.ledger_entries import LedgerEntries
from order.payments.overcharge import Overcharge
from order.payments.payment_review import PaymentReviewService
from order.payments.viva_payment_orders import order_viva_codes
from order.payments.viva_provider import VivaWalletPaymentProvider
from order.payments.viva_status_ids import (
    VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS,
    VIVA_REFUND_TRANSACTION_TYPE_IDS,
)
from order.refunds.service import RefundService
from order.webhooks.unbooked_payment import (
    note_event_for_unbooked_payment,
    payment_left_unbooked,
)
from order.webhooks.viva.verification import _verify_viva_reversal

logger = logging.getLogger(__name__)


def _handle_reversal_created(
    order, event_data, transaction_id, *, reported=None, parent=None
):
    """Book a refund Viva made against one of this order's payments.

    Mirrors ``handle_stripe_refund_made``: the refund becomes a
    ``PaymentTransaction`` row, ``LedgerEntries.record_refund`` derives
    ``payment_status`` from the ledger's sums, and ``order_refunded`` fires
    so the refund email, live WS toast, and Meta CAPI Refund event all run.
    ``Order.status`` is left untouched — deciding whether a reversal also
    means the goods are returned is a business call the admin owns.

    The event's ``TransactionId`` is the refund and ``ParentId`` the
    payment it reverses (:func:`_verify_viva_reversal`). The ledger holds
    every payment of the order (it can be paid twice, under two of its
    checkout codes), so the refund is attached to the payment ``ParentId``
    names. REFUNDED releases the gift-card redemption and the loyalty
    points, which come back once, with the last refund.

    A refund the in-app path already booked reaches us again as a 1797 of
    its own (Viva notifies every refund, whoever made it), and Viva
    redelivers: both hit the ledger's unique constraint on the refund
    transaction id and change nothing.

    A reversal whose type is a refund claim (``VIVA_REFUND_CLAIMED_*``) is a
    chargeback and goes to :func:`_record_viva_chargeback` instead, under the
    same key as a lost dispute read from the payment's status, so one
    dispute is booked once however Viva reports it.

    Returns ``OUTCOME_SKIPPED`` when the event changed nothing, so the
    audit row says so; ``None`` when a refund was booked.
    """

    logger.info(
        "Viva Wallet reversal created for order %s",
        order.id,
    )

    # Verify FIRST, whatever else could end the event early: a tenant that
    # does not own the transaction must answer 500 so the candidate loop
    # moves on (see ``_handle_payment_failed``).
    verified = _verify_viva_reversal(
        f"order {order.id}",
        transaction_id,
        order_viva_codes(order),
        VIVA_REFUND_TRANSACTION_TYPE_IDS
        | VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS,
        reported=reported,
    )
    if verified is None:
        return VivaWebhookEvent.OUTCOME_SKIPPED
    refunded, type_id = verified

    # The reversal must reverse one of THIS order's payments, not another
    # payment that happens to share its order code. Retrieve Transaction
    # does not document a parent id, so this is the event's own
    # ``ParentId``; it can only refuse, never grant — the reversal itself was
    # verified above, and the payment it is attached to comes from our own
    # ledger rows, the order's own ``payment_id``, or Viva saying the parent
    # was paid on one of the order's codes (:func:`_viva_charge_for`).
    parent_id = str(event_data.get("ParentId") or "")
    charge = _viva_charge_for(order, parent_id, transaction_id, reported=parent)
    if charge is None:
        logger.error(
            "Viva reversal %s names parent %r, which is none of order %s's "
            "payments — skipping",
            transaction_id,
            parent_id,
            order.id,
        )
        # The parent could not be read or is none of this order's: the
        # event cannot be judged, and recording it would let it stand in
        # for Viva's own event for this refund.
        return viva_settlement.OUTCOME_NOT_RECORDED

    if type_id in VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS:
        # A refund claim is money the cardholder's bank took back: a
        # chargeback, not a refund the merchant made.
        return _record_viva_chargeback(
            order, charge, Money(refunded, charge.amount.currency)
        )

    previous_payment_status = order.payment_status
    refund = Money(refunded, charge.amount.currency)
    refund_row, created = RefundService.book_refund(
        order, charge=charge, amount=refund, reference=transaction_id
    )
    if not created:
        logger.info(
            "Viva reversal %s is already recorded on order %s — skipping",
            transaction_id,
            order.id,
        )
        return VivaWebhookEvent.OUTCOME_SKIPPED

    RefundService.announce_reported_refund(
        order,
        previous_payment_status=previous_payment_status,
        amount=refund,
        refund_row=refund_row,
        details={
            "refund_id": transaction_id,
            "amount": str(refunded),
            "provider": "viva_wallet",
        },
    )

    # An order never confirmed must not stay PENDING with a refunded
    # payment unnoticed: no sweep selects a settled payment. One the
    # refund leaves holding none of the customer's money is canceled, its
    # stock released and anything paid by gift card or points given back.
    # One still holding part is flagged for the store as a charge that
    # does not match the order.
    # An order waiting for the store's review is the store's to close: the
    # refund is booked and the order stays on the worklist (a charge in
    # another currency is never booked, and a mismatched one is booked but
    # left unpaid, so the ledger may not say what is still at Viva).
    if (
        order.status != OrderStatus.PENDING
        or payment_hold.awaits_payment_review(order)
    ):
        return None
    held = Overcharge.held(order)
    if held <= 0:
        OrderLifecycleService.cancel_order(
            order,
            reason="Canceled: its payment was refunded before it was confirmed",
            refund_payment=False,
            customer_initiated=False,
        )
    else:
        PaymentReviewService.flag_payment_mismatch(
            order,
            payment_id=charge.provider_reference,
            provider=VivaWalletPaymentProvider.code,
            observed=Money(held, charge.amount.currency),
            expected=order.calculate_order_total_amount(),
        )
    return None


def _viva_charge_for(
    order, payment_id: str, event_reference: str, reported=None
):
    """The ledger's CHARGE of *order* for Viva transaction *payment_id*, or
    ``None`` when it is none of the order's payments.

    A payment of the order the ledger has not recorded is read from Viva
    once and recorded: the order's own ``payment_id`` (an order paid while
    the previous release was serving), or any transaction Viva says was
    paid on one of the order's codes. The second is a payment no webhook
    has booked yet (its 1796 is late, lost, or verified and waiting for
    the order's lock): a refund or dispute of it is booked against it;
    one Viva reports uncaptured is none. *reported* is Retrieve
    Transaction's answer for *payment_id*, read before the order was
    locked; nothing is read here. Raises ``RuntimeError`` (→ 500, Viva
    retries) when the order's own payment has no such answer, or Viva
    reports it uncaptured: retry rather than guess. *event_reference* is
    the id of the event asking (the refund's or the dispute's), which keys
    the one note a payment the ledger never held gets.
    """

    if not payment_id:
        return None
    charge = viva_settlement.ledger_charge(order, payment_id)
    if charge is not None:
        return charge
    if payment_left_unbooked(order, payment_id):
        note_event_for_unbooked_payment(
            order, payment_id, "Viva refund or dispute", event_reference
        )
        return None
    owned = bool(order.payment_id) and (
        payment_id.lower() == order.payment_id.lower()
    )
    if owned:
        payment_id = order.payment_id
        if reported is None:
            # Read before the lock when it is needed; never under it.
            raise RuntimeError(
                f"Viva payment {payment_id} was not read before the lock"
            )
    else:
        if reported is None or not viva_settlement.transaction_belongs_to_order(
            order, reported[1]
        ):
            return None
    charge = LedgerEntries.ensure_charge(
        order,
        provider_code=VivaWalletPaymentProvider.code,
        payment_id=payment_id,
        reported=reported,
    )
    if charge is None and owned:
        # The order's own payment could not be confirmed captured: retry.
        # Another transaction Viva reports uncaptured is no payment of it.
        raise RuntimeError(
            f"Viva captured amount unavailable for payment {payment_id}"
        )
    return charge


def _record_viva_chargeback(order, charge, amount):
    """Book a Viva chargeback of *amount* against *charge*, with the red
    history entry and the staff email. No customer email and no
    ``order_refunded``: nothing was paid back.

    Keyed on the CHARGE's own Viva transaction id, the original sale. The
    ledger's key includes the kind, so it cannot collide with the CHARGE row,
    and a refund claim (1797) and a lost dispute (2054) for the same sale hit
    the same key and book it once.

    Viva names only the whole sale, so *amount* is capped by the ledger at
    what the payment still holds (a sale partly refunded before the dispute).
    When nothing is left no row is written, but staff are still told, once:
    ``dispute_resolved_id`` remembers it, because every wallet movement of
    the dispute arrives as an event of its own.

    Returns ``OUTCOME_SKIPPED`` when it was already recorded or announced,
    ``None`` when it was booked or announced now.
    """

    reference = charge.provider_reference
    if (order.metadata or {}).get("dispute_resolved_id") == reference:
        return VivaWebhookEvent.OUTCOME_SKIPPED
    outcome = LedgerEntries.record_chargeback(
        order, charge=charge, amount=amount, reference=reference
    )
    if outcome.row is None:
        metadata = dict(order.metadata or {})
        metadata.pop("disputed", None)
        metadata["dispute_resolved_id"] = reference
        order.metadata = metadata
        order.save(update_fields=["metadata"])
    if not announce_chargeback(
        order,
        outcome,
        dispute_id=reference,
        provider_code=VivaWalletPaymentProvider.code,
    ):
        logger.info(
            "Viva chargeback for sale %s is already recorded on order %s — "
            "skipping",
            reference,
            order.id,
        )
        return VivaWebhookEvent.OUTCOME_SKIPPED
    return None
