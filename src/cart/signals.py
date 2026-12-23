"""The cart's receivers, connected from ``CartConfig.ready``."""

from __future__ import annotations

from typing import Any

from django import db
from django.db.models.signals import post_save
from django.dispatch import receiver
from django_tenants.utils import get_public_schema_name

from cart.checkout_reminder import forget_guest
from cart.reminder_switch import REMINDER_EMAIL
from emails.models import EVERY_MARKETING_TYPE, EmailOptOut


@receiver(post_save, sender=EmailOptOut, dispatch_uid="cart.forget_opted_out")
def forget_an_opted_out_guest(
    sender: type[EmailOptOut], instance: EmailOptOut, **kwargs: Any
) -> None:
    """Whoever opts out of the checkout reminders has the address a guest's
    cart holds deleted with it, in the opt-out's own transaction. Refusing
    the mail sent without consent does not: the guest ticked the box. Nor
    does a row for every type that lets the reminders through.

    A store's opt-outs only: ``emails`` is in ``public`` too, for the
    platform's own mail, where there are no carts, and an error here would
    undo the opt-out and the spam complaint that brought it."""
    if db.connection.schema_name == get_public_schema_name():
        return
    if (
        instance.type_key in (REMINDER_EMAIL, EVERY_MARKETING_TYPE)
        and REMINDER_EMAIL not in instance.except_types
    ):
        forget_guest(instance.address_hash)
