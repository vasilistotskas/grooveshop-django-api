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

An address told lately is not told again when the box is ticked anew
(``CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS``, :func:`_delivery_for`): its owner
could withdraw. The email log shows it, and that the email counted the very steps
of now, because both are in the id of the delivery: nothing is kept for it.

Once per consent. ``CheckoutVisit.informed_at`` is written only when the email
was sent, because a reminder rests on it, so it cannot be the claim: a worker
killed between a claim and the send would leave a guest who was never told and
is reminded. The claim is an advisory lock on the cart held across the send, as
for the review request: a second worker waits, then finds the visit stamped. An
attempt made again after a failure, or after a worker died with the email sent
and the visit not stamped, is the same delivery, which the email log and Resend
drop.
"""

from __future__ import annotations

import itertools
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
from core.retry import is_recipient_refused
from emails import optout, suppression
from emails import send as email_send
from emails.models import EmailLog
from emails.recipients import Recipient
from emails.registry import registry
from emails.status import NOT_SENT, Status
from order.models.order import Order
from user.services.subscription import has_confirmed_newsletter

_DELIVERIES = uuid.uuid5(
    uuid.NAMESPACE_URL, "grooveshop:reminder-consent-notice"
)
#: The log's word on a message that reached its owner, as far as is known:
#: over SMTP nothing says more than that it was taken.
_REACHED = frozenset({Status.SENT, Status.DELIVERED})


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

    A failure is raised, and leaves the consent untold for the next run. Only a
    refusal of the address itself ends it, and the address goes: a store whose
    own credentials or sender are refused says nothing about its guests.

    The visit is stamped with *now*, the start of the run, which is what the
    reminder's wait is counted from.
    """
    with held_across_calls(
        f"cart.consent_notice:{db.connection.schema_name}:{cart_id}"
    ):
        claimed = _claim(cart_id, hours, now)
        if claimed is None:
            return False
        notice, delivery = claimed
        try:
            left = email_send.was_sent(
                email_send.send_email(NOTICE_EMAIL, notice, ref=delivery)
            )
        except Exception as error:
            if is_recipient_refused(error):
                notice.consent().forget_address()
            raise
        if not left:
            notice.consent().forget_address()
            return False
        notice.consent().update(informed_at=now, updated_at=timezone.now())
        return True


@transaction.atomic
def _claim(
    cart_id: int, hours: Sequence[int], now: datetime
) -> tuple[ConsentNotice, uuid.UUID] | None:
    """What to write about the consent on this cart and the id of its delivery,
    or ``None``.

    Read under the cart's row lock, the lock checkout takes first, so an order
    being placed is waited for and then seen. Where no reminder could go out
    either, the address is not kept.

    The steps the email counts are written here, before it leaves, and only
    once: an attempt made again is the same delivery, whose first copy may have
    arrived, so it says the same though the store changed its list meanwhile.
    A visit whose address was told lately is stamped with that time instead.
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
    ):
        stop_reminding(cart)
        return None
    steps = steps_for(visit, hours)
    if has_confirmed_newsletter(visit.email) or not steps:
        return None
    told_hours = visit.told_hours or steps
    since = _last_order_at(visit.email, now) or now - GUEST_SEQUENCE_REST
    delivery, told_at = _delivery_for(visit, told_hours, since, now)
    if told_at is not None:
        visit.told_hours = told_hours
        visit.informed_at = told_at
        visit.save(update_fields=["told_hours", "informed_at", "updated_at"])
        return None
    if _told_often(visit.address_hash, since):
        stop_reminding(cart)
        return None
    if not offered_lines(cart) or visit.checkout_at <= _last_can_follow(
        steps, now
    ):
        return None
    if not visit.told_hours:
        visit.told_hours = told_hours
        visit.save(update_fields=["told_hours", "updated_at"])
    return ConsentNotice(visit), delivery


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


def _last_order_at(address: str, now: datetime) -> datetime | None:
    """When the address last ordered within ``GUEST_SEQUENCE_REST``: what it
    was told and reminded of before is over."""
    return (
        Order.objects.filter(
            email__same_mailbox=address,
            created_at__gt=now - GUEST_SEQUENCE_REST,
        )
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )


def _notices_to(address_hash: str) -> QuerySet[EmailLog]:
    return EmailLog.objects.filter(
        type_key=NOTICE_EMAIL, recipient_hash=address_hash, is_test=False
    )


def _delivery_for(
    visit: CheckoutVisit, steps: Sequence[int], since: datetime, now: datetime
) -> tuple[uuid.UUID, datetime | None]:
    """The delivery that tells the address of *visit* of *steps*, and when it reached it
    if it did lately enough to count for a new tick
    (``CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS``, and after *since*).

    The id is made of the address's hash, the steps and a number. So the log
    shows which steps an earlier email counted: one of other steps promised
    something else, and does not count. The number is that of the first
    delivery which did not leave (an attempt to make again) or is not made yet.

    One the provider still tries to deliver counts for the visit it was made
    for (its steps are written), never for a new tick.
    """
    counts = _REACHED | {Status.DELAYED} if visit.told_hours else _REACHED
    since = max(
        since,
        now - timedelta(days=settings.CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS),
    )
    rows = {row.uuid: row for row in _notices_to(visit.address_hash)}
    said = f"{db.connection.schema_name}|{visit.address_hash}|{list(steps)}"
    for number in itertools.count():
        delivery = uuid.uuid5(_DELIVERIES, f"{said}|{number}")
        row = rows.get(delivery)
        if row is None or row.status in NOT_SENT:
            break
        told_at = row.sent_at if row.status in counts else None
        if told_at is not None and told_at > since:
            return delivery, told_at
    return delivery, None


def _told_often(address_hash: str, since: datetime) -> bool:
    """Whether the address got as many of these emails since *since* as it may:
    somebody else may be typing it."""
    return (
        _notices_to(address_hash)
        .filter(sent_at__gt=since)
        .exclude(status__in=NOT_SENT)
        .count()
        >= settings.CHECKOUT_REMINDER_NOTICES_PER_ADDRESS
    )
