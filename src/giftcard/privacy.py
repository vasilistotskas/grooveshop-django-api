"""A gift card's personal data: what a data export lists and GDPR erasure
clears (``user.services.gdpr``).

A card is a bearer instrument: its balance and code survive any erasure, or
erasing a buyer would destroy somebody else's money. Only the subject's own
side of each row is cleared.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db.models import Q, QuerySet

from giftcard.enum import GiftCardPurchaseStatus
from giftcard.models import GiftCard, GiftCardPurchase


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


def erase_purchases(
    user,
    verified_emails: Iterable[str],
    *,
    placeholder_name: str,
    placeholder_email: str,
) -> int:
    """Clear the subject from the purchases they made.

    The card minted at payment holds its own copy of whom it is for, so a
    paid purchase loses the recipient and the message too. An unpaid one
    keeps them: its card is still to be minted from them.
    """
    purchases = _subject_purchases(user, verified_emails)
    # First: the next update changes the address guest purchases are found by.
    purchases.filter(status=GiftCardPurchaseStatus.PAID).update(
        recipient_email=placeholder_email,
        recipient_name=placeholder_name,
        message="",
    )
    return purchases.update(
        buyer_email=placeholder_email, sender_name=placeholder_name
    )


def erase_recipient(
    user, own_emails: Iterable[str], *, placeholder_name: str
) -> int:
    """Clear the subject from the cards issued to them as their recipient.

    A card they bought for somebody else is issued to them too, and keeps
    that address: it is where the card still has to go.
    """
    own = Q()
    for email in own_emails:
        own |= Q(recipient_email__same_mailbox=email)
    return (
        GiftCard.objects.filter(issued_to=user)
        .exclude(Q(purchase__buyer=user) & ~own)
        .update(recipient_email="", recipient_name=placeholder_name)
    )
