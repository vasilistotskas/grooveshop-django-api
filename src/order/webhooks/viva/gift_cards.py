"""Viva events for a gift card purchase, and a dispute raised on one."""

import logging
from decimal import Decimal

from django.db import transaction
from django.http import JsonResponse

from giftcard.enum import GiftCardPurchaseStatus
from giftcard.models import GiftCardPurchase
from giftcard.services import GiftCardService
from giftcard.withdrawals import GiftCardWithdrawalService
from order.enum.status import (
    PaymentStatus,
)
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments import viva_settlement
from order.payments.provider import provider_amount
from order.payments.viva_status_ids import (
    VIVA_DISPUTE_LOST_STATUS_ID,
    VIVA_DISPUTE_OPEN_STATUS_IDS,
    VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS,
    VIVA_REFUND_TRANSACTION_TYPE_IDS,
)
from order.webhooks.viva.verification import (
    _verify_viva_reversal,
    _verify_viva_terminal_transaction,
)

logger = logging.getLogger(__name__)


def _process_gift_card_purchase_event(
    *,
    purchase,
    event_type_id,
    event_data: dict,
    transaction_id: str,
    txn_hash: str,
    order_code: str,
) -> JsonResponse:
    """Viva webhook state-machine for a gift-card PURCHASE.

    Mirrors the order path's guarantees: Retrieve-Transaction
    verification (an error raises so the multi-tenant candidate loop
    can try the true owner), a strict amount guard against the
    purchase value, and ``VivaWebhookEvent`` DB-level idempotency.
    Completion itself is additionally idempotent via the purchase
    status guard in ``GiftCardService.complete_purchase``.
    """

    if (
        transaction_id
        and event_type_id is not None
        and VivaWebhookEvent.objects.filter(
            transaction_id=transaction_id, event_type_id=event_type_id
        ).exists()
    ):
        logger.info(
            "Viva gift-card webhook already processed | event_type=%s | "
            "txn_hash=%s (idempotency hit)",
            event_type_id,
            txn_hash,
        )
        return JsonResponse({"status": "ok"})

    try:
        # Retrieve Transaction is an HTTP call: it is answered before the
        # purchase row is locked, never under it. The branch below judges
        # the answer under the lock.
        reported = _read_gift_card_event(
            purchase, event_type_id, event_data, transaction_id
        )
        with transaction.atomic():
            purchase = (
                type(purchase).objects.select_for_update().get(pk=purchase.pk)
            )

            # The read above judged the event from an unlocked purchase. A
            # purchase that moved since needs an answer it does not have:
            # refuse (500, Viva redelivers and the next delivery reads
            # first) rather than send a request under the lock.
            if (
                reported is None
                and transaction_id
                and _gift_card_event_needs_viva(
                    purchase, event_type_id, event_data
                )
            ):
                raise RuntimeError(
                    "Gift-card purchase changed between the Viva read and "
                    f"the lock for txn {transaction_id}"
                )

            outcome = VivaWebhookEvent.OUTCOME_PROCESSED
            if event_type_id == 1796:
                if not viva_settlement.event_reports_finished_payment(
                    event_data
                ):
                    outcome = viva_settlement.OUTCOME_NOT_RECORDED
                elif not transaction_id:
                    logger.error(
                        "Viva gift-card event 1796 without TransactionId "
                        "for purchase %s — cannot verify, skipping",
                        purchase.uuid,
                    )
                    outcome = viva_settlement.OUTCOME_NOT_RECORDED
                else:
                    verified_status, verified_data = reported
                    problem = _gift_card_payment_problem(
                        purchase, verified_data
                    )
                    if problem:
                        logger.error(
                            "Viva gift-card txn %s is not purchase %s's "
                            "payment: %s — refusing to complete",
                            transaction_id,
                            purchase.uuid,
                            problem,
                        )
                        outcome = VivaWebhookEvent.OUTCOME_SKIPPED
                        verified_status = None
                    if verified_status == PaymentStatus.COMPLETED:
                        GiftCardService.complete_purchase(
                            purchase, transaction_id=str(transaction_id)
                        )
                        logger.info(
                            "Gift card purchase %s completed via Viva "
                            "webhook (txn_hash=%s)",
                            purchase.uuid,
                            txn_hash,
                        )
                    elif outcome == VivaWebhookEvent.OUTCOME_PROCESSED:
                        if verified_status == PaymentStatus.PENDING:
                            logger.warning(
                                "Viva gift-card txn %s still in progress "
                                "(status=%s) — refusing to acknowledge so "
                                "Viva redelivers",
                                transaction_id,
                                verified_status,
                            )
                            # Nothing else settles a purchase: no sweep or
                            # return page reads Viva for it, so a 200 here
                            # would lose the payment.
                            return JsonResponse(
                                {"status": "payment_in_progress"}, status=503
                            )
                        else:
                            logger.warning(
                                "Viva gift-card txn %s not completed "
                                "(status=%s) — skipping",
                                transaction_id,
                                verified_status,
                            )
                            outcome = VivaWebhookEvent.OUTCOME_SKIPPED
            elif event_type_id == 1798:
                if (
                    purchase.status != GiftCardPurchaseStatus.PENDING
                    or not _verify_viva_terminal_transaction(
                        f"gift-card purchase {purchase.uuid}",
                        transaction_id,
                        {PaymentStatus.FAILED, PaymentStatus.CANCELED},
                        "payment_failed",
                        reported=reported,
                    )
                ):
                    outcome = VivaWebhookEvent.OUTCOME_SKIPPED
                else:
                    purchase.status = GiftCardPurchaseStatus.FAILED
                    purchase.save(update_fields=["status"])
                    logger.info(
                        "Gift card purchase %s marked FAILED via Viva webhook",
                        purchase.uuid,
                    )
            elif event_type_id == 1797:
                # A reversal DESTROYS stored value — it cancels the purchase
                # and voids every untouched card it issued. The event body is
                # unauthenticated, and the Viva order code that resolves the
                # purchase is visible to the buyer in the checkout URL, so
                # this must never run on the event's say-so: the refund has
                # to be verified AND carry this purchase's own order code.
                subject = f"gift-card purchase {purchase.uuid}"
                verified = _verify_viva_reversal(
                    subject,
                    transaction_id,
                    {str(purchase.payment_id)},
                    VIVA_REFUND_TRANSACTION_TYPE_IDS
                    | VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS,
                    reported=reported,
                )
                refunded = None if verified is None else verified[0]
                if verified is None:
                    outcome = VivaWebhookEvent.OUTCOME_SKIPPED
                elif verified[1] in VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS:
                    # A refund claim is the cardholder's bank taking the
                    # money back: the whole purchase, however much it
                    # names.
                    outcome = GiftCardService.handle_purchase_reversal(purchase)
                else:
                    # The card is the whole purchase: a goodwill refund of
                    # part of it must not void value the buyer still owns,
                    # so refunds add up and the card is voided once they
                    # reach the purchase amount. Each refund is counted
                    # once: its id is the idempotency key checked above,
                    # and the unique ``VivaWebhookEvent`` row written below
                    # in the same transaction rolls this increment back for
                    # a parallel duplicate that got past that check.
                    purchase.refunded_amount += refunded
                    purchase.save(update_fields=["refunded_amount"])
                    if purchase.refunded_amount < purchase.amount.amount:
                        # A withdrawal's refund is the unused part alone.
                        GiftCardWithdrawalService.recheck(purchase.pk)
                        logger.warning(
                            "Viva has refunded %s of %s for %s: the card "
                            "is voided once the refunds reach the whole "
                            "purchase",
                            purchase.refunded_amount,
                            purchase.amount,
                            subject,
                        )
                    else:
                        outcome = GiftCardService.handle_purchase_reversal(
                            purchase
                        )
            else:
                logger.info(
                    "Unhandled Viva event type %s for gift-card purchase %s",
                    event_type_id,
                    purchase.uuid,
                )
                outcome = VivaWebhookEvent.OUTCOME_SKIPPED

            if (
                outcome != viva_settlement.OUTCOME_NOT_RECORDED
                and transaction_id
                and event_type_id is not None
            ):
                VivaWebhookEvent.objects.create(
                    transaction_id=transaction_id,
                    event_type_id=event_type_id,
                    order=None,
                    order_code=str(order_code),
                    status_id=event_data.get("StatusId", "") or "",
                    outcome=outcome,
                )
    except Exception:
        logger.exception(
            "Viva gift-card webhook processing failed for purchase %s",
            purchase.uuid,
        )
        return JsonResponse({"error": "processing failed"}, status=500)

    return JsonResponse({"status": "ok"})


def _gift_card_event_needs_viva(
    purchase, event_type_id, event_data: dict
) -> bool:
    """Whether the branch for *event_type_id* judges a Retrieve Transaction
    answer for *purchase* as it is now (the event carrying a transaction)."""

    if event_type_id == 1796:
        return viva_settlement.event_reports_finished_payment(event_data)
    if event_type_id == 1798:
        return purchase.status == GiftCardPurchaseStatus.PENDING
    return event_type_id == 1797


def _read_gift_card_event(
    purchase, event_type_id, event_data: dict, transaction_id: str
):
    """What a gift-card purchase event reads from Viva before the purchase
    row is locked: Retrieve Transaction for the events that verify one
    (the answer the branch judges under the lock), or ``None`` when the
    branch will refuse the event without reading it.

    Raises ``RuntimeError`` when Viva cannot be read, as the branch did.
    """
    if not transaction_id or not _gift_card_event_needs_viva(
        purchase, event_type_id, event_data
    ):
        return None
    return viva_settlement.retrieve_transaction(transaction_id)


def _gift_card_payment_problem(purchase, verified_data) -> str | None:
    """Why the VERIFIED Viva transaction is not the payment of *purchase*;
    ``None`` when it is.

    The same three-way check the order path makes (``viva_settlement.handle_payment_created``):
    the transaction must carry THIS purchase's own order code, its currency
    must be the purchase's, and its amount must be the purchase amount.
    Currency and amount are required, not optional: a transaction that does
    not report them proves nothing about what was paid. Without the order
    code, anyone could post their own real transaction against another
    payment's order code and mint a card from it.

    An absent order code raises (see ``viva_settlement.transaction_belongs_to_codes``).
    """
    if not viva_settlement.transaction_belongs_to_codes(
        {str(purchase.payment_id)},
        verified_data,
        f"gift-card purchase {purchase.uuid}",
    ):
        return "it carries another order code"
    currency = verified_data.get("currency")
    if currency != purchase.amount.currency.code:
        return f"its currency is {currency!r}"
    amount = provider_amount(verified_data.get("amount"))
    if amount is None:
        return "it reports no readable amount"
    if abs(amount - purchase.amount.amount) > Decimal("0.01"):
        return f"its amount is {amount}, not {purchase.amount.amount}"
    return None


def _viva_gift_card_purchase_for(order_code, sale_id: str):
    """The gift-card purchase paid by Viva sale *sale_id* under *order_code*
    (locked), or ``None`` when it is none of this store's purchases."""

    return (
        GiftCardPurchase.objects.select_for_update()
        .filter(
            provider_code="viva_wallet",
            payment_id=str(order_code),
            provider_transaction_id__iexact=sale_id,
        )
        .first()
    )


def _follow_gift_card_dispute(purchase, raw_status: str, sale_id: str) -> str:
    """What a dispute state of a gift-card purchase's sale does to the card.

    Opened: nothing is voided yet (the money is still the merchant's to
    defend), staff are told. Lost: the payment is gone, so the card is
    voided and what was spent is recorded. Won, or any other status: nothing.
    Returns the ``VivaWebhookEvent`` outcome.
    """

    if raw_status in VIVA_DISPUTE_OPEN_STATUS_IDS:
        told = GiftCardService.alert_purchase_disputed(purchase, sale_id)
        return (
            VivaWebhookEvent.OUTCOME_PROCESSED
            if told
            else VivaWebhookEvent.OUTCOME_SKIPPED
        )
    if raw_status == VIVA_DISPUTE_LOST_STATUS_ID:
        return GiftCardService.handle_purchase_reversal(purchase)
    return VivaWebhookEvent.OUTCOME_SKIPPED
