import logging
import smtplib
from datetime import timedelta

import requests
from django.db import connection
from django.utils import timezone

from core import celery_app
from core.db.locks import held_across_calls
from core.monitored_task import MonitoredTask
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    TRANSIENT_ERRORS,
    is_recipient_refused,
    is_unprocessable,
)
from core.store_settings import store_setting
from emails.send import send_email, was_sent
from emails.status import Status
from giftcard import delivery, receipt_documents
from giftcard.emails import GiftCardNotDelivered, GiftCardWithdrawalAlert
from giftcard.enum import GiftCardPurchaseStatus
from giftcard.models import GiftCard, GiftCardPurchase, GiftCardWithdrawal
from giftcard.services import GiftCardService
from giftcard.withdrawals import GiftCardWithdrawalService
from order.models.order import Order

logger = logging.getLogger(__name__)


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def deliver_gift_card_email(self, gift_card_id: int) -> dict:
    """Email the gift card to its recipient, once: ``delivered_at``. An
    address that refuses it is counted (``giftcard.delivery``).

    The purchase, the admin's resend, the daily sweep and every copy of one
    of their tasks (a retry, a message delivered again, the sweep's copy of
    a publish) funnel through here, and two can run at the same moment. So
    ``delivered_at`` is read and the mail sent under an advisory lock on the
    card (``core.db.locks.held_across_calls``): the second run finds the card
    delivered. A worker that dies mid-send takes the lock with it, and the
    run after it sends the card again rather than never.
    """
    with held_across_calls(
        f"giftcard.delivery:{connection.schema_name}:{gift_card_id}"
    ):
        return _deliver(gift_card_id)


def _deliver(gift_card_id: int) -> dict:
    try:
        card = GiftCard.objects.select_related(
            "issued_to", "purchase__buyer"
        ).get(id=gift_card_id)
    except GiftCard.DoesNotExist:
        logger.error("Gift card %s not found for delivery", gift_card_id)
        return {"status": "error", "reason": "not_found"}

    if card.delivered_at is not None:
        return {"status": "skipped", "reason": "already_delivered"}
    # Read again here: the card may have changed since it was queued. Not
    # whether it is due: the admin's resend sends one before its date.
    if not GiftCard.objects.mailable().filter(pk=card.pk).exists():
        return {"status": "skipped", "reason": "not_mailable"}

    ref = delivery.begin(card)
    if ref is None:
        return {"status": "skipped", "reason": "already_refused"}
    try:
        deliveries = send_email("giftcard.delivery", card, ref=ref)
    except smtplib.SMTPRecipientsRefused as error:
        if not is_recipient_refused(error):
            raise
        delivery.record_refusal(ref, delivery.Refusal.REFUSED)
        return {"status": "skipped", "reason": "refused"}
    except requests.HTTPError as error:
        if not is_unprocessable(error):
            raise
        delivery.record_refusal(ref, delivery.Refusal.REJECTED)
        return {"status": "skipped", "reason": "rejected"}
    if not was_sent(deliveries):
        status = deliveries[0].status
        if status is Status.SKIPPED_SUPPRESSED:
            delivery.record_refusal(ref, delivery.Refusal.SUPPRESSED)
        return {"status": "skipped", "reason": status}

    if not delivery.mark_delivered(ref):
        return {"status": "skipped", "reason": "refused"}
    logger.info("Delivered gift card %s", card.pk)
    return {"status": "success", "gift_card_id": card.id}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def deliver_scheduled_gift_cards(self) -> dict:
    """Daily sweep: send every card its recipient should have by now
    (``GiftCardQuerySet.due_for_delivery``): the delivery date arrived, or
    an earlier attempt sent nothing (gift cards were off, the mail failed,
    its task was lost). An address that keeps refusing it is left alone after
    a few attempts, and staff are told (``giftcard.delivery``).

    Paused while gift cards are off: the recipient could not redeem the
    card, so it goes out on the first sweep after they are back on.
    """

    if not GiftCardService.is_enabled():
        return {"status": "skipped", "reason": "gift cards off"}

    sent = 0
    for card in GiftCard.objects.due_for_delivery():
        # .delay(), never .apply(): the eager path does NOT carry the
        # ``_schema_name`` header that ``TenantTask`` stamps, so the
        # delivery would run against the public schema — where the
        # giftcard table does not exist — and the failure would be
        # swallowed into an EagerResult (CELERY_TASK_EAGER_PROPAGATES is
        # False in production), leaving the card permanently undelivered
        # while this sweep still reported success.
        deliver_gift_card_email.delay(card.id)
        sent += 1
    return {"status": "success", "sent": sent}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_gift_card_purchase_receipt(self, purchase_id: int) -> dict:
    """Confirmation email to the BUYER after payment lands: the durable
    record of the contract, with the model withdrawal form and the terms the
    purchase was made under (``giftcard.receipt_documents``).

    Not a tax document — a multi-purpose voucher sale is outside VAT
    scope (the recipient gets the card itself via
    ``deliver_gift_card_email``).
    """

    try:
        purchase = GiftCardPurchase.objects.select_related(
            "buyer", "terms_version"
        ).get(id=purchase_id)
    except GiftCardPurchase.DoesNotExist:
        logger.error("Gift card purchase %s not found", purchase_id)
        return {"status": "error", "reason": "not_found"}

    if purchase.status != GiftCardPurchaseStatus.PAID:
        return {"status": "skipped", "reason": "not_paid"}
    if not purchase.buyer_email:
        return {"status": "skipped", "reason": "no_buyer_email"}

    deliveries = send_email(
        "giftcard.purchase_receipt",
        purchase,
        attachments=receipt_documents.receipt_attachments(purchase),
    )
    if not was_sent(deliveries):
        return {"status": "skipped", "reason": deliveries[0].status}
    logger.info("Sent gift card purchase receipt for %s", purchase.uuid)
    return {"status": "success", "purchase_id": purchase.id}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_gift_card_expiry_reminders(self) -> dict:
    """Daily sweep: warn recipients whose card expires soon.

    Only of a card they were sent: the reminder carries its code, so it
    would hand over one that waits for its delivery date, or one staff
    issued and chose not to send. A card due and unsent is the delivery
    sweep's, and is reminded of once it is sent.

    Window is merchant-tunable (``GIFT_CARD_EXPIRY_REMINDER_DAYS``,
    0 disables); each card is reminded exactly once via
    ``expiry_reminder_sent_at``. Paused while gift cards are off, when
    nothing expires either.
    """

    if not GiftCardService.is_enabled():
        return {"status": "skipped", "reason": "gift cards off"}

    days = int(store_setting("GIFT_CARD_EXPIRY_REMINDER_DAYS") or 0)
    if days <= 0:
        return {"status": "skipped", "reason": "disabled"}

    window_end = timezone.now() + timedelta(days=days)
    due = (
        GiftCard.objects.mailable()
        .filter(
            delivered_at__isnull=False,
            expires_at__lte=window_end,
            expiry_reminder_sent_at__isnull=True,
        )
        .select_related("issued_to", "purchase__buyer")
    )

    sent = 0
    for card in due:
        deliveries = send_email("giftcard.expiry_reminder", card)
        if not was_sent(deliveries):
            # The type is off for the whole store: no card is reminded now,
            # and each stays unreminded for the run after it is back on.
            return {"status": "skipped", "reason": deliveries[0].status}
        card.expiry_reminder_sent_at = timezone.now()
        card.save(update_fields=["expiry_reminder_sent_at"])
        sent += 1

    return {"status": "success", "sent": sent}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def sync_gift_card_pause(self) -> dict:
    """The store switched gift cards off or on: record the pause, or close
    it and move active cards' expiry forward by it."""

    GiftCardService.sync_pause()
    return {"status": "success"}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def expire_gift_cards(self) -> dict:
    """Daily sweep: EXPIRE-out the remaining balance of expired cards."""

    expired = GiftCardService.expire_cards()
    return {"status": "success", "expired": expired}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def credit_refund_to_gift_cards(self, order_id: int) -> dict:
    """Return the order's whole gift-card redemption to its source card(s)."""

    try:
        order = Order.objects.get(id=order_id)
    except Order.DoesNotExist:
        logger.error("Order %s not found for gift-card refund", order_id)
        return {"status": "error", "reason": "order_not_found"}

    credited = GiftCardService.credit_refund(order)
    return {"status": "success", "credited": str(credited)}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_gift_card_not_delivered_email(
    self, gift_card_id: int, refusal: str
) -> bool:
    """Tell the store's staff that a card's email does not arrive. Nothing to
    tell once they corrected the address or sent the card again."""
    card = (
        GiftCard.objects.select_related("purchase")
        .filter(pk=gift_card_id, delivery_refused_at__isnull=False)
        .exclude(recipient_email="")
        .first()
    )
    if card is None:
        return False
    return was_sent(
        send_email(
            "team.giftcard_not_delivered",
            GiftCardNotDelivered(card, delivery.Refusal(refusal)),
        )
    )


def _withdrawal(withdrawal_id: int) -> GiftCardWithdrawal | None:
    withdrawal = (
        GiftCardWithdrawal.objects.select_related("purchase__buyer")
        .filter(pk=withdrawal_id)
        .first()
    )
    if withdrawal is None:
        logger.error("Gift card withdrawal %s not found", withdrawal_id)
    return withdrawal


def _send_withdrawal_email(
    type_key: str, withdrawal_id: int, payload: object
) -> bool:
    deliveries = send_email(type_key, payload)
    if not was_sent(deliveries):
        logger.warning(
            "%s for gift card withdrawal %s not sent (%s)",
            type_key,
            withdrawal_id,
            deliveries[0].status,
        )
        return False
    return True


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_gift_card_withdrawal_received_email(self, withdrawal_id: int) -> bool:
    """The acknowledgement the law requires, to the buyer: the statement and
    when it was sent, on a durable medium."""
    withdrawal = _withdrawal(withdrawal_id)
    if withdrawal is None:
        return False
    return _send_withdrawal_email(
        "giftcard.withdrawal_received", withdrawal_id, withdrawal
    )


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_gift_card_withdrawal_alert_email(
    self, withdrawal_id: int, *, again: bool = False
) -> bool:
    """Tell the store's staff there is money to refund."""
    withdrawal = _withdrawal(withdrawal_id)
    if withdrawal is None:
        return False
    return _send_withdrawal_email(
        "team.giftcard_withdrawal_received",
        withdrawal_id,
        GiftCardWithdrawalAlert(
            withdrawal,
            owed=GiftCardWithdrawalService.owed(withdrawal.purchase),
            again=again,
        ),
    )


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def recheck_gift_card_withdrawal(self, purchase_id: int) -> None:
    """Bring a purchase's withdrawal statement in line with its money after
    value returned to its card (``GiftCardWithdrawalService.recheck``). Safe
    to run again."""
    GiftCardWithdrawalService.recheck(purchase_id)
