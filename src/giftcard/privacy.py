"""A gift card purchase's personal data: what a data export lists
(``user.services.gdpr``)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db.models import Q

from giftcard.models import GiftCardPurchase


def export_purchases(
    user, verified_emails: Iterable[str]
) -> list[dict[str, Any]]:
    """The gift cards the subject bought: the account's purchases, and the
    guest purchases made with one of its verified addresses."""
    theirs = Q(buyer=user)
    for email in verified_emails:
        theirs |= Q(buyer__isnull=True, buyer_email__same_mailbox=email)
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
        for purchase in GiftCardPurchase.objects.filter(theirs).order_by("pk")
    ]
