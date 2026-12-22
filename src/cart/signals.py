"""The cart's receivers, connected from ``CartConfig.ready``."""

from __future__ import annotations

from typing import Any

from django.db.models.signals import post_save
from django.dispatch import receiver

from cart.checkout_reminder import REMINDER_EMAIL, forget_guest
from emails.models import EVERY_MARKETING_TYPE, EmailOptOut


@receiver(post_save, sender=EmailOptOut, dispatch_uid="cart.forget_opted_out")
def forget_an_opted_out_guest(
    sender: type[EmailOptOut], instance: EmailOptOut, **kwargs: Any
) -> None:
    """Whoever opts out of the checkout reminders has the address a guest's
    cart holds deleted with it, in the opt-out's own transaction."""
    if instance.type_key in (REMINDER_EMAIL, EVERY_MARKETING_TYPE):
        forget_guest(instance.address_hash)
