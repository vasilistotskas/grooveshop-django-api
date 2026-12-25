"""A gift card's personal data: what a data export lists and GDPR erasure
clears (``user.services.gdpr``).

A card is a bearer instrument: its balance and code survive any erasure, or
erasing a buyer would destroy somebody else's money. What is cleared is the
subject's own. A card bought for somebody else keeps the address, which is the
recipient's (its delivery and its expiry reminder go there), and the name and
message the gift was sent with.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db.models import F, Q, QuerySet
from django.utils import timezone

from giftcard.enum import GiftCardPurchaseStatus
from giftcard.models import (
    GiftCard,
    GiftCardPurchase,
    GiftCardWithdrawal,
)


def _subject_purchases(
    user, verified_emails: Iterable[str]
) -> QuerySet[GiftCardPurchase]:
    """The gift cards the subject bought: the account's purchases, and the
    guest purchases made with one of its verified addresses."""
    theirs = Q(buyer=user)
    for email in verified_emails:
        theirs |= Q(buyer__isnull=True, buyer_email__same_mailbox=email)
    return GiftCardPurchase.objects.filter(theirs)


def export_purchases(
    user, verified_emails: Iterable[str]
) -> list[dict[str, Any]]:
    return [
        {
            "id": purchase.id,
            "uuid": str(purchase.uuid),
            "status": purchase.status,
            "amount": {
                "amount": str(purchase.amount.amount),
                "currency": str(purchase.amount.currency),
            },
            "buyer_email": purchase.buyer_email,
            "sender_name": purchase.sender_name,
            "recipient_email": purchase.recipient_email,
            "recipient_name": purchase.recipient_name,
            "message": purchase.message,
            "deliver_at": (
                purchase.deliver_at.isoformat() if purchase.deliver_at else None
            ),
            "created_at": purchase.created_at.isoformat(),
        }
        for purchase in _subject_purchases(user, verified_emails).order_by("pk")
    ]


def export_withdrawals(
    user, verified_emails: Iterable[str]
) -> list[dict[str, Any]]:
    """The withdrawal statements sent for the gift cards the subject bought."""
    return [
        {
            "purchase_id": withdrawal.purchase_id,
            "full_name": withdrawal.full_name,
            "email": withdrawal.email,
            "reason": withdrawal.reason,
            "status": withdrawal.status,
            "submitted_at": withdrawal.submitted_at.isoformat(),
        }
        for withdrawal in GiftCardWithdrawal.objects.filter(
            purchase__in=_subject_purchases(user, verified_emails)
        ).order_by("pk")
    ]


def export_issued_cards(user) -> list[dict[str, Any]]:
    """The cards linked to the account ("My gift cards"), whoever paid for
    them. Never the code, which is as good as the money on the card."""
    return [
        {
            "id": card.id,
            "purchase_id": card.purchase_id,
            "status": card.status,
            "value": {
                "amount": str(card.initial_value.amount),
                "currency": str(card.initial_value.currency),
            },
            "sender_name": card.sender_name,
            "recipient_email": card.recipient_email,
            "recipient_name": card.recipient_name,
            "message": card.message,
            "expires_at": (
                card.expires_at.isoformat() if card.expires_at else None
            ),
            "created_at": card.created_at.isoformat(),
        }
        for card in GiftCard.objects.filter(issued_to=user).order_by("pk")
    ]


def export_gift_cards(
    user, verified_emails: Iterable[str]
) -> dict[str, list[dict[str, Any]]]:
    """The gift card sections of the data export, by name."""
    verified = list(verified_emails)
    return {
        "gift_cards": export_issued_cards(user),
        "gift_card_purchases": export_purchases(user, verified),
        "gift_card_withdrawals": export_withdrawals(user, verified),
    }


def erase_gift_cards(
    user,
    verified_emails: Iterable[str],
    *,
    placeholder_name: str,
    placeholder_email: str,
) -> dict[str, int]:
    """Clear the subject from the gift cards they hold, the purchases they
    made and those purchases' withdrawal statements, and return how many of
    each. What is owed on a statement stays visible to staff."""
    verified = list(verified_emails)
    # Locked before anything is read: a payment landing meanwhile is waited
    # for, and the card it mints is then found.
    ids = list(
        _subject_purchases(user, verified)
        .select_for_update()
        .values_list("pk", flat=True)
    )
    own = Q()
    for email in [user.email, *verified]:
        own |= Q(recipient_email__same_mailbox=email)
    # By the ids read above: the statements of purchases the subject made.
    withdrawals = GiftCardWithdrawal.objects.filter(purchase_id__in=ids).update(
        full_name=placeholder_name,
        email=placeholder_email,
        reason="",
        staff_note="",
        personal_data_erased_at=timezone.now(),
    )
    # Cards first: the purchase's buyer address, cleared below, tells a card
    # bought for oneself.
    cards = _erase_cards(user, ids, own, placeholder_name)
    purchases = _erase_purchases(
        GiftCardPurchase.objects.filter(pk__in=ids),
        own,
        placeholder_name,
        placeholder_email,
    )
    return {
        "giftcards_scrubbed": cards,
        "giftcard_purchases_scrubbed": purchases,
        "giftcard_withdrawals_scrubbed": withdrawals,
    }


def _erase_cards(
    user, purchase_ids: list[int], own: Q, placeholder_name: str
) -> int:
    bought = Q(purchase_id__in=purchase_ids)
    for_oneself = own | Q(
        recipient_email__same_mailbox=F("purchase__buyer_email")
    )
    cleared = GiftCard.objects.filter(bought & for_oneself).update(
        recipient_email="",
        recipient_name=placeholder_name,
        sender_name="",
        message="",
    )
    # A card issued to the account by the store names them as its recipient.
    return cleared + (
        GiftCard.objects.filter(issued_to=user)
        .exclude(bought)
        .update(recipient_email="", recipient_name=placeholder_name)
    )


def _erase_purchases(
    purchases: QuerySet[GiftCardPurchase],
    own: Q,
    placeholder_name: str,
    placeholder_email: str,
) -> int:
    minted_states = (
        GiftCardPurchaseStatus.PAID,
        GiftCardPurchaseStatus.CANCELED,
    )
    paid = purchases.filter(status__in=minted_states)
    # A payment can still land on these, and their card is minted from them.
    unpaid = purchases.exclude(status__in=minted_states)
    paid.update(
        recipient_email=placeholder_email,
        recipient_name=placeholder_name,
        message="",
    )
    # Bought for oneself, there is nobody left to send an unpaid one to.
    unpaid.filter(
        own | Q(recipient_email__same_mailbox=F("buyer_email"))
    ).update(recipient_email="", recipient_name=placeholder_name, message="")
    # No address: no receipt is sent to an erased buyer. No name: the card's
    # email then says nothing of who sent it.
    return paid.update(
        buyer_email=placeholder_email, sender_name=placeholder_name
    ) + unpaid.update(buyer_email="", sender_name="")
