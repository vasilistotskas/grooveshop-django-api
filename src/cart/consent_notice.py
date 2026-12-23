"""The email that tells a guest they agreed to checkout reminders.

A guest agrees by a box at the checkout, for an address nobody has checked. So
before any reminder the store writes to the address that this consent was given,
for what, and how to withdraw it: Directive 2/2011 of the Greek data protection
authority, article 4(2)(a), asks for it wherever consent to email is given on a
web page. It is no marketing: it goes out although the address refused the mail
sent without consent, and names no product.

When it leaves and when a reminder may follow it are the two waits in
``settings`` (``CHECKOUT_REMINDER_NOTICE_AFTER_MINUTES``,
``CHECKOUT_REMINDER_AFTER_NOTICE_HOURS``); ``checkout_reminder.may_be_reminded``
is the reminder's side. Whoever could not get a reminder gets no email about
them either, and the address kept for them goes, as it does everywhere else.

Once per consent. ``CheckoutVisit.informed_at`` is written only when the email
was sent, because a reminder rests on it, so it cannot be the claim: a worker
killed between a claim and the send would leave a guest who was never told and
is reminded. The claim is an advisory lock on the cart held across the send, as
for the review request: a second worker waits, then finds the visit stamped. An
attempt made again after a failure, or after a worker died with the email sent
and the visit not stamped, is the same delivery (``ConsentNotice.delivery_ref``),
which the email log and the provider drop.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django import db
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from cart.checkout_reminder import (
    had_its_sequence,
    offered_lines,
    ordered_since,
    steps_for,
    stop_reminding,
)
from cart.models import Cart, CheckoutVisit
from cart.reminder_switch import (
    GUEST_SEQUENCE_REST,
    NOTICE_EMAIL,
    REMINDER_EMAIL,
    reminded_for,
)
from cart.services import CartService
from core.db.locks import held_across_calls
from core.retry import is_permanent_failure
from emails import optout, suppression
from emails import send as email_send
from emails.models import EmailLog
from emails.recipients import Recipient
from emails.registry import registry
from emails.status import NOT_SENT
from order.models.order import Order
from user.services.subscription import has_confirmed_newsletter


@dataclass(frozen=True, slots=True)
class ConsentNotice:
    """What the email says about the consent *visit* holds. The limits it
    states are of the steps the visit keeps (``told_hours``), and
    ``checkout_reminder.steps_for`` holds the reminders to them."""

    visit: CheckoutVisit

    @property
    def reminders(self) -> int:
        """How many reminders can follow, at most."""
        return len(self.visit.told_hours)

    @property
    def days(self) -> int:
        """How many days after the last visit to the checkout the last can."""
        return math.ceil(
            reminded_for(self.visit.told_hours) / timedelta(days=1)
        )

    @property
    def delivery_ref(self) -> uuid.UUID:
        """The delivery, the same for every attempt at it. The visit's
        sequence names the consent: another address and a tick after a
        withdrawal have another one."""
        return uuid.uuid5(
            self.visit.sequence, f"notice:{self.visit.address_hash}"
        )

    def consent(self) -> QuerySet[CheckoutVisit]:
        """The visit while it holds this very consent: none once the guest
        ordered, took it back or gave another address."""
        return CheckoutVisit.objects.filter(
            pk=self.visit.pk,
            sequence=self.visit.sequence,
            address_hash=self.visit.address_hash,
        ).exclude(email="")

    def recipients(self) -> list[Recipient]:
        """Who to write to, read as the email is about to leave: an order
        placed since the claim, on this cart or another, leaves nobody."""
        visit = self.consent().select_related("cart").first()
        if visit is None or ordered_since(
            visit.cart, visit.email, visit.checkout_at
        ):
            return []
        return [Recipient(address=visit.email, language=visit.language)]


def carts_to_tell(hours: Sequence[int], now: datetime) -> list[int]:
    """The guests' carts whose consent is untold, whose checkout was left long
    enough ago, and whose last reminder can still follow the email."""
    return list(
        CheckoutVisit.objects.consented()
        .filter(
            informed_at__isnull=True,
            checkout_at__lte=_left_before(now),
            checkout_at__gt=_last_can_follow(hours, now),
        )
        .exclude(email="")
        .order_by("checkout_at")
        .values_list("cart_id", flat=True)
    )


def _left_before(now: datetime) -> datetime:
    return now - timedelta(
        minutes=settings.CHECKOUT_REMINDER_NOTICE_AFTER_MINUTES
    )


def _last_can_follow(hours: Sequence[int], now: datetime) -> datetime:
    """A checkout left by this moment is too old: the last reminder's time is
    over before the wait after an email sent now is."""
    wait = timedelta(hours=settings.CHECKOUT_REMINDER_AFTER_NOTICE_HOURS)
    return now + wait - reminded_for(hours)


def tell_guest(cart_id: int, hours: Sequence[int], now: datetime) -> bool:
    """Send the email about the consent on this cart, if it is still to be
    sent; whether it left.

    A failure is raised. One that another attempt may cure leaves the consent
    untold, for the next run; any other ends it, and the address goes: no
    reminder may follow an email that cannot be delivered.
    """
    with held_across_calls(
        f"cart.consent_notice:{db.connection.schema_name}:{cart_id}"
    ):
        notice = _claim(cart_id, hours, now)
        if notice is None:
            return False
        try:
            left = email_send.was_sent(
                email_send.send_email(
                    NOTICE_EMAIL, notice, ref=notice.delivery_ref
                )
            )
        except Exception as error:
            if is_permanent_failure(error):
                notice.consent().forget_address()
            raise
        if not left:
            notice.consent().forget_address()
            return False
        notice.consent().update(
            informed_at=timezone.now(), updated_at=timezone.now()
        )
        return True


@transaction.atomic
def _claim(
    cart_id: int, hours: Sequence[int], now: datetime
) -> ConsentNotice | None:
    """What to write about the consent on this cart, or ``None``.

    Read under the cart's row lock, the lock checkout takes first, so an order
    being placed is waited for and then seen. Where no reminder could go out
    either, the address is not kept.

    The steps the email counts are written here, before it leaves, and only
    once: an attempt made again is the same delivery, whose first copy may have
    arrived, so it says the same though the store changed its list meanwhile.
    """
    cart = (
        Cart.objects.select_for_update()
        .filter(pk=cart_id, user__isnull=True)
        .first()
    )
    visit = (
        CheckoutVisit.objects.select_for_update()
        .filter(
            pk=cart_id,
            informed_at__isnull=True,
            checkout_at__lte=_left_before(now),
        )
        .exclude(email="")
        .first()
    )
    if cart is None or visit is None:
        return None
    if (
        CartService.orders_awaiting_on(cart)
        or ordered_since(cart, visit.email, visit.checkout_at)
        or not _reminders_may_reach(visit, now)
        or _told_often(visit.email, now)
    ):
        stop_reminding(cart)
        return None
    if has_confirmed_newsletter(visit.email) or not offered_lines(cart):
        return None
    steps = steps_for(visit, hours)
    if not steps or visit.checkout_at <= _last_can_follow(steps, now):
        return None
    if not visit.told_hours:
        visit.told_hours = steps
        visit.save(update_fields=["told_hours", "updated_at"])
    return ConsentNotice(visit)


def _reminders_may_reach(visit: CheckoutVisit, now: datetime) -> bool:
    """Whether a reminder could go to the address: its owner did not withdraw
    or refuse every marketing email, no hold keeps marketing from it, and it
    did not have its sequence elsewhere. Whether the store sends them at all is
    the email's own gate (``cart.emails.RemindersGate``)."""
    reminder = registry.get(REMINDER_EMAIL)
    return (
        not optout.is_consent_withdrawn(visit.email, reminder)
        and suppression.blocking(visit.email, reminder) is None
        and not had_its_sequence(visit.email, visit.sequence, now)
    )


def _told_often(address: str, now: datetime) -> bool:
    """Whether the address got as many of these emails as it may in
    ``GUEST_SEQUENCE_REST``, without an order of its own since: somebody else
    may be typing it."""
    since = now - GUEST_SEQUENCE_REST
    ordered_at = (
        Order.objects.filter(email__same_mailbox=address, created_at__gt=since)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    return (
        EmailLog.objects.filter(
            type_key=NOTICE_EMAIL,
            recipient_hash=optout.address_hash(address),
            sent_at__gt=ordered_at or since,
            is_test=False,
        )
        .exclude(status__in=NOT_SENT)
        .count()
        >= settings.CHECKOUT_REMINDER_NOTICES_PER_ADDRESS
    )
