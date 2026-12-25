"""The gift card emails: their types, builders and samples.

``emails.EmailsConfig`` imports this module at boot. What stays with the
tasks (``giftcard.tasks``) is choosing WHEN to send: the delivery and
reminder claims and the bookkeeping after a send.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum, auto
from typing import Any
from uuid import UUID

from django import urls
from django.utils.translation import gettext, gettext_noop
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from core.utils.i18n import get_user_language
from core.utils.tenant_urls import get_tenant_api_base_url
from emails.declare import customer_email, staff_email
from emails.gates import FeatureGate
from emails.models import EmailLog
from emails.recipients import Recipient
from emails.status import Status
from emails.types import RenderEnv
from giftcard import delivery, receipt_documents
from giftcard.enum import (
    GiftCardDisputeStatus,
    GiftCardPurchaseStatus,
)
from giftcard.models import GiftCard, GiftCardPurchase, GiftCardWithdrawal
from order.emails.context import withdrawal_and_seller
from tenant import features
from tenant.credentials import tenant_site_name

TEMPLATE_DIR = "emails/giftcard"


@dataclass(frozen=True, slots=True)
class GiftCardWithdrawalAlert:
    """A withdrawal statement with money to refund: *again* when the store
    was told of the statement before and there is more to pay, or it was told
    to wait."""

    withdrawal: GiftCardWithdrawal
    owed: Decimal
    again: bool


@dataclass(frozen=True, slots=True)
class GiftCardNotDelivered:
    """A gift card whose recipient's address refuses its email."""

    card: GiftCard
    refusal: delivery.Refusal


class GiftCardReversalReason(StrEnum):
    """What went wrong with a purchase's payment, and what the amount of its
    :class:`GiftCardReversal` is."""

    #: Reversed; the amount is what the store cannot get back.
    LOST = auto()
    #: In dispute; the amount is what the buyer is still to be paid.
    DISPUTED = auto()
    #: A dispute was won; the amount is what the buyer is still to be paid.
    DISPUTE_WON = auto()
    #: The provider won a dispute that staff had recorded as lost.
    WON_AFTER_LOSS = auto()
    #: A refund of the amount failed.
    REFUND_FAILED = auto()


@dataclass(frozen=True, slots=True)
class GiftCardReversal:
    """A gift card purchase whose payment went wrong."""

    purchase: GiftCardPurchase
    reason: GiftCardReversalReason
    amount: Decimal
    #: What orders used of its card and have not given back.
    used: Decimal


def _card(card: GiftCard, env: RenderEnv) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "card": card,
        "balance": card.balance,
    }


def _refused(log: EmailLog, reported: Status) -> None:
    """The provider reported on a card's email. A complaint is no refusal:
    the recipient has it."""
    match reported:
        case Status.BOUNCED:
            delivery.record_refusal(log.uuid, delivery.Refusal.REFUSED)
        case Status.PROVIDER_SUPPRESSED:
            delivery.record_refusal(log.uuid, delivery.Refusal.SUPPRESSED)
        case Status.FAILED:
            delivery.record_failure(log.uuid)


def _not_delivered(
    alert: GiftCardNotDelivered, env: RenderEnv
) -> dict[str, Any]:
    """Names the card by its number, never by its code."""
    card = alert.card
    return {
        "site": tenant_site_name(),
        "card": card,
        "refusal": alert.refusal.value,
        "tried_again": alert.refusal is delivery.Refusal.FAILED
        and delivery.is_swept(card),
        "admin_url": get_tenant_api_base_url()
        + urls.reverse("admin:giftcard_giftcard_change", args=[card.pk]),
    }


def _sample_not_delivered(env: RenderEnv) -> GiftCardNotDelivered:
    card = _sample_card(env)
    card.pk = 34
    card.recipient_email = "recipient@example.com"
    card.purchase = _sample_purchase(env)
    return GiftCardNotDelivered(card, delivery.Refusal.REFUSED)


def _purchase(purchase: GiftCardPurchase, env: RenderEnv) -> dict[str, Any]:
    """The receipt is the contract's durable record (art. 8(7) of Directive
    2011/83/EU): the right of withdrawal, the seller, and as PDFs the model
    form and the terms (``giftcard.receipt_documents``). The body names only
    the documents the message carries; a preview, which carries none, shows
    it as it is meant to go."""
    language = env.language
    attached = {attachment.filename for attachment in env.attachments}
    recorded = purchase.terms_version_id is not None
    return {
        "site": tenant_site_name(),
        "purchase": purchase,
        # With gift cards off the card's email is not sent until they are on
        # again, nor can the card pay at checkout, so the receipt promises
        # neither.
        "card_is_sent": features.feature_on("gift_cards"),
        "withdrawal_days": purchase.withdrawal_period_days,
        **withdrawal_and_seller(language),
        "form_attached": env.is_preview
        or receipt_documents.withdrawal_form_filename(
            purchase, language=language
        )
        in attached,
        "terms_attached": (env.is_preview and recorded)
        or receipt_documents.terms_filename(purchase, language=language)
        in attached,
    }


def _card_recipient(card: GiftCard) -> list[Recipient]:
    """The card's recipient, in the language it was bought in; a card staff
    issued in the language of the account it was issued to."""
    if not card.recipient_email:
        return []
    return [
        Recipient(
            address=card.recipient_email,
            language=card.purchase.email_language
            if card.purchase
            else get_user_language(card.issued_to),
        )
    ]


def _buyer_recipient(purchase: GiftCardPurchase) -> list[Recipient]:
    if not purchase.buyer_email:
        return []
    return [
        Recipient(
            address=purchase.buyer_email,
            language=purchase.email_language,
        )
    ]


def _sample_card(env: RenderEnv) -> GiftCard:
    card = GiftCard(
        code="GC-SAMPLE-0001",
        initial_value=Money(Decimal("50.00"), "EUR"),
        recipient_email=env.recipient.address,
        recipient_name="Giorgos",
        sender_name="Maria",
        message="Happy birthday!",
        expires_at=datetime(2030, 1, 31, 12, 0, tzinfo=UTC),
    )
    # What ``GiftCard.balance`` reads instead of querying the ledger.
    vars(card)["ledger_total"] = Decimal("50.00")
    return card


def _sample_purchase(env: RenderEnv) -> GiftCardPurchase:
    return GiftCardPurchase(
        id=12,
        buyer_email=env.recipient.address,
        amount=Money(Decimal("50.00"), "EUR"),
        recipient_email="recipient@example.com",
        recipient_name="Giorgos",
        sender_name="Maria",
        message="Happy birthday!",
        deliver_at=datetime(2030, 1, 1, 9, 0, tzinfo=UTC),
    )


def _withdrawal(
    withdrawal: GiftCardWithdrawal, env: RenderEnv
) -> dict[str, Any]:
    purchase = withdrawal.purchase
    return {
        "site": tenant_site_name(),
        "withdrawal": withdrawal,
        "purchase": purchase,
        "submitted_at": withdrawal.submitted_at,
        # What the buyer was owed when they sent it.
        "refund": Money(withdrawal.owed_at_submit, purchase.amount.currency),
    }


def _withdrawal_alert(
    alert: GiftCardWithdrawalAlert, env: RenderEnv
) -> dict[str, Any]:
    return {
        **_withdrawal(alert.withdrawal, env),
        "owed": Money(alert.owed, alert.withdrawal.purchase.amount.currency),
        "again": alert.again,
        "disputed": alert.withdrawal.purchase.dispute_status
        == GiftCardDisputeStatus.OPEN,
    }


def _withdrawal_recipient(withdrawal: GiftCardWithdrawal) -> list[Recipient]:
    return [
        Recipient(
            address=withdrawal.email,
            language=withdrawal.purchase.email_language,
        )
    ]


def _sample_withdrawal(env: RenderEnv) -> GiftCardWithdrawal:
    return GiftCardWithdrawal(
        purchase=_sample_purchase(env),
        full_name="Maria Papadopoulou",
        email=env.recipient.address,
        reason="Changed my mind.",
        submitted_at=datetime(2030, 1, 2, 9, 0, tzinfo=UTC),
        owed_at_submit=Decimal("50.00"),
        card_was_active=True,
    )


def _sample_withdrawal_alert(env: RenderEnv) -> GiftCardWithdrawalAlert:
    withdrawal = _sample_withdrawal(env)
    return GiftCardWithdrawalAlert(
        withdrawal, owed=withdrawal.owed_at_submit, again=False
    )


def _reversal(alert: GiftCardReversal, env: RenderEnv) -> dict[str, Any]:
    purchase = alert.purchase
    # The outcomes share one type, one switch and one template.
    match alert.reason:
        case GiftCardReversalReason.REFUND_FAILED:
            headline = gettext("Gift card refund failed")
        case GiftCardReversalReason.DISPUTED:
            headline = gettext("Gift card payment disputed")
        case GiftCardReversalReason.DISPUTE_WON:
            headline = gettext("Gift card dispute closed: pay the buyer")
        case GiftCardReversalReason.WON_AFTER_LOSS:
            headline = gettext("Gift card dispute won after all")
        case GiftCardReversalReason.LOST:
            headline = gettext(
                "Gift card spent before its payment was reversed"
            )
    return {
        "site": tenant_site_name(),
        "reason": alert.reason.value,
        "headline": headline,
        "purchase_uuid": purchase.uuid,
        "amount": purchase.amount,
        # What the reason's sentence names; no money when nothing is due.
        "sum": Money(alert.amount, purchase.amount.currency),
        "is_due": alert.amount > 0,
        "used": Money(alert.used, purchase.amount.currency),
        "is_used": alert.used > 0,
        "dispute_open": purchase.dispute_status == GiftCardDisputeStatus.OPEN,
        "dispute_lost": purchase.dispute_status == GiftCardDisputeStatus.LOST,
        # Reversed by refunds or a dispute: its card is empty and blocked.
        "voided": purchase.status == GiftCardPurchaseStatus.CANCELED,
    }


def _sample_reversal(env: RenderEnv) -> GiftCardReversal:
    return GiftCardReversal(
        GiftCardPurchase(
            uuid=UUID("00000000-0000-4000-8000-0000000000e1"),
            amount=Money(Decimal("50.00"), "EUR"),
        ),
        GiftCardReversalReason.LOST,
        Decimal("20.00"),
        used=Decimal("20.00"),
    )


_gift_cards = FeatureGate(feature="gift_cards", label=_("Gift cards feature"))

customer_email(
    "giftcard.delivery",
    title=_("Gift card delivery"),
    description=_(
        "Sent to the person a gift card was given to, with its code."
    ),
    area="gift_cards",
    templates=f"{TEMPLATE_DIR}/gift_card_delivery",
    subject=gettext_noop("[{site}] You received a gift card!"),
    build_context=_card,
    sample=_sample_card,
    recipients=_card_recipient,
    gates=(_gift_cards,),
    on_refusal=_refused,
)
# Not gated on the gift cards feature: a bounce can be reported after the
# store switched it off, and this is told once.
staff_email(
    "team.giftcard_not_delivered",
    area="team",
    title=_("Gift card not delivered"),
    description=_(
        "Tells the store's staff that the recipient's address refuses a gift "
        "card's email, so that they correct it."
    ),
    templates=f"{TEMPLATE_DIR}/gift_card_not_delivered",
    subject=gettext_noop("[{site}] A gift card did not reach its recipient"),
    build_context=_not_delivered,
    sample=_sample_not_delivered,
)
customer_email(
    "giftcard.purchase_receipt",
    title=_("Gift card purchase confirmation"),
    description=_("Sent to the buyer of a gift card once the payment lands."),
    area="gift_cards",
    templates=f"{TEMPLATE_DIR}/gift_card_purchase_receipt",
    subject=gettext_noop("[{site}] Your gift card purchase"),
    build_context=_purchase,
    sample=_sample_purchase,
    recipients=_buyer_recipient,
    # Not gated on the gift cards feature: the confirmation of a purchase
    # that was paid is owed whether or not the store still sells cards.
)
customer_email(
    "giftcard.expiry_reminder",
    title=_("Gift card expiry reminder"),
    description=_("Sent once, shortly before an unused gift card expires."),
    area="gift_cards",
    templates=f"{TEMPLATE_DIR}/gift_card_expiry_reminder",
    subject=gettext_noop("[{site}] Your gift card expires soon"),
    build_context=_card,
    sample=_sample_card,
    recipients=_card_recipient,
    required=False,
    gates=(_gift_cards,),
)
# Not gated on the gift cards feature: the right to withdraw, and the refund
# it asks for, do not depend on whether the store still sells cards.
customer_email(
    "giftcard.withdrawal_received",
    title=_("Gift card withdrawal received"),
    description=_(
        "The acknowledgement the law requires of a buyer's withdrawal from "
        "a gift card purchase."
    ),
    area="gift_cards",
    templates=f"{TEMPLATE_DIR}/gift_card_withdrawal_received",
    subject=gettext_noop("[{site}] We received your withdrawal"),
    build_context=_withdrawal,
    sample=_sample_withdrawal,
    recipients=_withdrawal_recipient,
)
staff_email(
    "team.giftcard_withdrawal_received",
    area="team",
    title=_("Gift card withdrawal statement"),
    description=_(
        "Tells the store's staff that a buyer withdrew from a gift card "
        "purchase, or that value came back to the card since, and what to "
        "refund."
    ),
    templates=f"{TEMPLATE_DIR}/gift_card_withdrawal_alert",
    subject=gettext_noop("[{site}] Gift card withdrawal: refund to make"),
    build_context=_withdrawal_alert,
    sample=_sample_withdrawal_alert,
)
staff_email(
    "ops.gift_card_reversal",
    area="ops",
    title=_("Gift card whose payment was reversed or disputed"),
    description=_(
        "Tells the store's staff that the payment of a gift card purchase "
        "was disputed, or reversed after the card was partly spent, or that "
        "a refund of it failed."
    ),
    templates="emails/ops/gift_card_reversal",
    subject=gettext_noop("[{site}] {headline}"),
    build_context=_reversal,
    sample=_sample_reversal,
    # Not gated on the gift cards feature: a store that switched it off
    # can still have a sold card whose payment is reversed or disputed.
)
