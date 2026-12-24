"""A gift card withdrawal statement's personal data: what a data export
lists and GDPR erasure clears (``user.services.gdpr``)."""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from giftcard.models import GiftCardWithdrawal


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


def erase_withdrawals(
    user, *, placeholder_name: str, placeholder_email: str
) -> int:
    """Clear the subject from their statements; what is owed on them stays
    visible to staff. Run before the purchases lose their buyer: the
    statements are found by it."""
    return GiftCardWithdrawal.objects.filter(purchase__buyer=user).update(
        full_name=placeholder_name,
        email=placeholder_email,
        reason="",
        staff_note="",
        personal_data_erased_at=timezone.now(),
    )
