"""Gift cards' personal data: what a data export lists and what GDPR erasure
clears (``user.services.gdpr``)."""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from giftcard.models import (
    GiftCard,
    GiftCardPurchase,
    GiftCardWithdrawal,
)


def export_withdrawals(user) -> list[dict[str, Any]]:
    """The withdrawal statements the subject sent for gift cards they
    bought."""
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
            purchase__buyer=user
        ).order_by("pk")
    ]


def erase_gift_cards(
    user, *, placeholder_name: str, placeholder_email: str
) -> dict[str, int]:
    """Clear the subject from the gift cards and purchases they hold or made,
    and from their withdrawal statements.

    Gift cards are bearer instruments: the balance and the code must survive,
    or erasing a buyer would destroy a stranger's money. Only the SUBJECT's
    side of each row is scrubbed, and which side that is depends on which FK
    points at them:

    - ``issued_to`` is the subject: they are the recipient, so
      ``recipient_email``/``recipient_name`` are theirs.
    - ``buyer`` is the subject: they are the purchaser, so
      ``buyer_email``/``sender_name`` are theirs, while the recipient fields
      belong to a third party still holding a live card.

    A statement is cleared before the purchases lose their buyer, which it is
    found by; what is owed on it stays visible to staff."""
    cards = GiftCard.objects.filter(issued_to=user).update(
        recipient_email="", recipient_name=placeholder_name
    )
    withdrawals = GiftCardWithdrawal.objects.filter(
        purchase__buyer=user
    ).update(
        full_name=placeholder_name,
        email=placeholder_email,
        reason="",
        staff_note="",
        personal_data_erased_at=timezone.now(),
    )
    purchases = GiftCardPurchase.objects.filter(buyer=user).update(
        buyer_email=placeholder_email, sender_name=placeholder_name
    )
    return {
        "giftcards_scrubbed": cards,
        "giftcard_withdrawals_scrubbed": withdrawals,
        "giftcard_purchases_scrubbed": purchases,
    }
