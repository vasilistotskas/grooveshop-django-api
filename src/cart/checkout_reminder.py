"""The reminder to a shopper who left the checkout.

A checkout visit is recorded when the checkout page prices the cart
(``POST /cart/quote``): stock is reserved only as the order is placed, so a
reservation never exists for a shopper who left before that. The store's
``CHECKOUT_ABANDONMENT_REMINDER_HOURS`` lists after how many hours without
an order each reminder goes out, and
``order.tasks.send_checkout_abandonment_emails`` sends the ones due, hourly.

Who may get one is law, not taste: the reminder is marketing, and Greek law
3471/2006 art. 11(3) (ePrivacy art. 13(2)) allows it without consent only to
a customer of the store. So an account gets it with a completed purchase
here; a newsletter subscription is no ground for it, since its consent is to
news and offers. A guest gets it only by ticking the checkout's marketing box
(``POST /cart/checkout-reminder``), and nobody else does. ``EmailOptOut``
wins over all of it, in ``send_email``. A buyer who refused the mail sent
without consent (``MARKETING_WITHOUT_CONSENT``) gets none as an account; a
guest's tick is consent of its own, so that refusal leaves it standing.

Nobody confirms the address a guest types, so a reminder can reach somebody
who never visited the store. What bounds that: the email that tells the address
of the consent first (``cart.consent_notice``) and the time to withdraw it
(:func:`may_be_reminded`), one sequence per address in ``GUEST_SEQUENCE_REST``
unless it ordered since, the endpoint's throttle, and an email that says why it
came and how to stop it.

A step is spent under the cart's lock before its email is sent, so two
workers never send it twice, and an order being placed on the cart at that
moment is waited for and then seen. An attempt made again after a failure is
the same delivery (``DueReminder.delivery_ref``), so a provider that took the
first one drops it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django import db
from django.conf import settings
from django.db import Error, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from cart import notice_log
from cart.models import (
    Cart,
    CartItem,
    CheckoutVisit,
    ReminderConsent,
)
from cart.reminder_switch import (
    GUEST_SEQUENCE_REST,
    REMINDER_EMAIL,
    reminded_for,
    reminder_hours,
    reminders_are_sent,
)
from cart.services import CartService
from core.db.locks import held_across_calls
from emails import optout
from emails.models import EmailLog
from emails.recipients import Recipient, customer_of
from emails.registry import registry
from emails.status import NOT_SENT, Status
from order.inventory.reservations import StockReservations
from order.models.order import Order
from order.payments.unpaid_orders import ReplaceableOrders
from tenant import features
from user.services.subscription import has_confirmed_newsletter
lazy from cart.models.checkout_visit import CheckoutVisitQuerySet

logger = logging.getLogger(__name__)

#: A shopper who comes back to the checkout within a day of a reminder
#: continues the sequence it belongs to; only a later visit starts a new one.
#: Without it a shopper who follows the link and leaves again would be
#: reminded from the first step each time.
SEQUENCE_REST = timedelta(days=1)

#: The checkout asks for a quote on every change: one visit is written this
#: often at most, so a step can be this much early.
VISIT_RESOLUTION = timedelta(minutes=5)

#: The run is hourly, and two runs a number of hours apart start a little more
#: or less than that apart (the queue): a wait of hours is counted in runs, to
#: the nearest. Else one that ended seconds after a run started took an hour more.
HALF_A_RUN = timedelta(minutes=30)

#: The longest a quote may wait for the visit's row.
VISIT_LOCK_TIMEOUT_MS = 100


def _still_reminded_after(hours: Sequence[int], now: datetime) -> datetime:
    """A checkout left before this moment gets no reminder any more: every
    step is past its catch-up time."""
    if not hours:
        return now
    return now - reminded_for(hours)


def note_checkout_visit(cart: Cart) -> None:
    """Record that *cart* is at the checkout now. A guest's only when they
    asked to be reminded: there is nothing to keep about anybody else, nor
    about anybody while the store sends no reminder.

    The quote calls it, so it never fails one nor holds it up: a database
    error is logged, and a row somebody else holds is left alone.
    """
    if not reminders_are_sent():
        return
    now = timezone.now()
    try:
        visits = CheckoutVisit.objects.filter(cart=cart)
        seen_at = visits.values_list("checkout_at", flat=True).first()
        if seen_at is None and cart.user_id is None:
            return
        if seen_at is not None and seen_at > now - VISIT_RESOLUTION:
            return
        with transaction.atomic():
            with db.connection.cursor() as cursor:
                cursor.execute(
                    f"SET LOCAL lock_timeout = {VISIT_LOCK_TIMEOUT_MS}"
                )
            if cart.user_id is None:
                visits.update(checkout_at=now, updated_at=now)
                return
            CheckoutVisit.objects.bulk_create(
                [CheckoutVisit(cart=cart, checkout_at=now)],
                update_conflicts=True,
                unique_fields=["cart"],
                update_fields=["checkout_at", "updated_at"],
            )
    except Error:
        logger.warning(
            "The checkout visit of cart %s is not recorded",
            cart.pk,
            exc_info=True,
        )


@dataclass(frozen=True, slots=True)
class GuestConsent:
    """What a guest agreed to at the checkout, and the request it came in."""

    email: str
    text: str
    language: str
    ip: str | None
    user_agent: str


@transaction.atomic
def remind_guest(cart: Cart, consent: GuestConsent) -> bool:
    """The guest at the checkout of *cart* ticked the marketing box: keep
    the address and the consent, for the reminders alone.

    Only that the box was ticked is kept, and an address kept before is
    deleted, when no reminder could go to the address: the store sends none,
    its owner opted out (which a new tick does not lift), it had its sequence
    (``GUEST_SEQUENCE_REST``), or the cart's order waits for its payment. The
    caller answers the same either way, and so does the cart
    (``Cart.checkout_reminder_requested``).

    Taken under the cart's lock, so a tick that arrives as the order is
    placed waits for it. False when the cart is gone by then.
    """
    locked = (
        Cart.objects.select_for_update()
        .filter(pk=cart.pk, user__isnull=True)
        .first()
    )
    if locked is None:
        return False
    hashed = optout.address_hash(consent.email)
    now = timezone.now()
    visit, _created = CheckoutVisit.objects.update_or_create(
        cart=locked, defaults={"checkout_at": now, "consented_at": now}
    )
    if visit.address_hash != hashed or _sequence_is_over(visit, now):
        # Another address starts a sequence of its own, and a box ticked once
        # the reminders are over is a new consent.
        visit.address_hash = hashed
        visit.sequence = uuid.uuid4()
        visit.last_step_hours = 0
        visit.last_sent_at = None
        visit.informed_at = None
        visit.told_hours = []
    if (
        not reminders_are_sent()
        or optout.is_consent_withdrawn(
            consent.email, registry.get(REMINDER_EMAIL)
        )
        or had_its_sequence(consent.email, visit.sequence, now)
        or CartService.orders_awaiting_on(locked)
    ):
        CheckoutVisit.objects.filter(cart=locked).forget_address()
        return True
    visit.email = consent.email
    visit.language = consent.language
    visit.consent_text = consent.text
    visit.consent_ip = consent.ip
    visit.consent_user_agent = consent.user_agent[
        : CheckoutVisit.consent_user_agent.field.max_length
    ]
    visit.save()
    return True


def _sequence_is_over(visit: CheckoutVisit, at: datetime) -> bool:
    """Whether a visit to the checkout at *at* no longer continues the sequence
    of the last reminder sent for *visit*."""
    return (
        visit.last_sent_at is not None
        and at > visit.last_sent_at + SEQUENCE_REST
    )


def end_reminders(cart: Cart) -> None:
    """Forget the checkout of *cart*, a guest's address and consent with it:
    the cart became an order (called in the order's transaction, under the
    cart's lock), or the guest took the consent back."""
    CheckoutVisit.objects.filter(cart=cart).delete()


def stop_reminding(cart: Cart) -> None:
    """No reminder follows this checkout of *cart*, which stands. A guest's
    address goes; that they ticked the box stays, for the reason may be the
    address's (it ordered, or was reminded, elsewhere)."""
    if cart.user_id is None:
        CheckoutVisit.objects.filter(cart=cart).forget_address()
    else:
        end_reminders(cart)


def ended_visits() -> QuerySet[CheckoutVisit]:
    """The visits no reminder can follow any more: every step is past its
    catch-up time, or the store sends none."""
    return CheckoutVisit.objects.filter(
        checkout_at__lte=_still_reminded_after(reminder_hours(), timezone.now())
    )


def forget_told_guests() -> int:
    """Delete the addresses kept past the time the email about their consent
    gave (``CheckoutVisit.told_hours``), which says that the store deletes them
    then: a store that added a later step since still does. Returns how many."""
    now = timezone.now()
    told = CheckoutVisit.objects.exclude(email="").exclude(told_hours=[])
    return sum(
        told.filter(
            told_hours=steps, checkout_at__lte=now - reminded_for(steps)
        ).forget_address()
        for steps in told.values_list("told_hours", flat=True).distinct()
    )


def expired_consents() -> QuerySet[ReminderConsent]:
    """The proofs whose ``GUEST_SEQUENCE_REST`` is over."""
    return ReminderConsent.objects.filter(
        last_sent_at__lte=timezone.now() - GUEST_SEQUENCE_REST
    )


def forget_guest(address_hash: str) -> None:
    """The owner of the address opted out: no reminder will need it."""
    CheckoutVisit.objects.filter(address_hash=address_hash).forget_address()


def reminder_recipient(cart: Cart) -> Recipient | None:
    """Who a reminder about *cart* may be sent to, ``None`` when nobody."""
    user = cart.user
    if user is None:
        visit = (
            CheckoutVisit.objects.filter(cart=cart).exclude(email="").first()
        )
        if visit is None:
            return None
        return Recipient(
            address=visit.email, language=visit.language, consented=True
        )
    if (
        not user.email
        or not features.feature_on("customer_accounts")
        or not Order.objects.purchased().filter(user=user).exists()
    ):
        return None
    return customer_of(user)


def may_be_reminded(visit: CheckoutVisit, now: datetime) -> bool:
    """Whether the guest of *visit* knows of the consent it holds: the email
    that says so left ``CHECKOUT_REMINDER_AFTER_NOTICE_HOURS`` hourly runs ago
    (``HALF_A_RUN``), or the address proved before that it is theirs by
    confirming a newsletter (Directive 2/2011 of the Greek data protection
    authority, art. 4(2)(a) and (b)(dd)).

    Before the first reminder the email log is asked what became of that email
    since: one still on its way is waited for, and one that did not arrive
    leaves the guest untold (:func:`_forget_a_lost_notice`), for the run to
    tell them again."""
    wait = timedelta(hours=settings.CHECKOUT_REMINDER_AFTER_NOTICE_HOURS)
    status = None
    if visit.last_step_hours == 0:
        status = notice_log.status_of(visit)
        _forget_a_lost_notice(visit, status)
    return (
        visit.informed_at is not None
        and status != Status.DELAYED
        and visit.informed_at + wait <= now + HALF_A_RUN
    ) or has_confirmed_newsletter(visit.email)


def _forget_a_lost_notice(visit: CheckoutVisit, status: Status | None) -> None:
    """Clear ``informed_at`` when *status* says the email did not arrive. No
    row says nothing against it: the visit is stamped only once the email was
    taken, and the log keeps a row for a day at least, in which the provider
    reports a failure. To tell the guest again would be a second copy."""
    if status is None or status in notice_log.REACHED | {Status.DELAYED}:
        return
    visit.informed_at = None
    visit.save(update_fields=["informed_at", "updated_at"])


def steps_for(visit: CheckoutVisit, hours: Sequence[int]) -> list[int]:
    """The steps of *hours*, the store's list now, at which the shopper of
    *visit* may be reminded: every one, but for a guest whose email about the
    consent was written only those it counted. It says how many reminders can
    follow and until when, and a list made longer since does not change that."""
    if not visit.told_hours:
        return list(hours)
    return [step for step in hours if step in visit.told_hours]


def offered_lines(cart: Cart) -> list[CartItem]:
    """The lines of *cart* the shopper could order now, in the active
    language (parler fixes a product's language when it is loaded): a
    product withdrawn or short of stock is not offered back, by the
    checkout's own rule (``StockReservations.units_for_carts``)."""
    lines = list(
        cart.items.select_related("product").prefetch_related(
            "product__translations"
        )
    )
    units = StockReservations.units_for_cart(
        cart,
        [(line.product, line.quantity) for line in lines],
        replaceable=ReplaceableOrders(cart),
    )
    return [line for line in lines if units[line.product_id] >= line.quantity]


def ordered_since(cart: Cart, address: str, since: datetime) -> bool:
    """Whether the shopper ordered after *since*, on any cart or device."""
    shopper = Q(email__same_mailbox=address)
    if cart.user_id is not None:
        shopper |= Q(user_id=cart.user_id)
    return Order.objects.filter(shopper, created_at__gte=since).exists()


def _reminded_lately(address: str, now: datetime) -> bool:
    """Whether a reminder left for an account's *address* within
    ``SEQUENCE_REST``, about a cart it no longer has included. A guest's has
    ``GUEST_SEQUENCE_REST``."""
    return (
        EmailLog.objects.filter(
            type_key=REMINDER_EMAIL,
            recipient_hash=optout.address_hash(address),
            sent_at__gt=now - SEQUENCE_REST,
            is_test=False,
        )
        .exclude(status__in=NOT_SENT)
        .exists()
    )


def had_its_sequence(address: str, sequence: uuid.UUID, now: datetime) -> bool:
    """Whether a guest's *address* was reminded in another sequence than
    *sequence* within ``GUEST_SEQUENCE_REST`` and did not order since."""
    reminded_at = (
        ReminderConsent.objects.filter(
            address_hash=optout.address_hash(address),
            last_sent_at__gt=now - GUEST_SEQUENCE_REST,
        )
        .exclude(sequence=sequence)
        .order_by("-last_sent_at")
        .values_list("last_sent_at", flat=True)
        .first()
    )
    return (
        reminded_at is not None
        and not Order.objects.filter(
            email__same_mailbox=address, created_at__gte=reminded_at
        ).exists()
    )


@dataclass(frozen=True, slots=True)
class DueReminder:
    """A step spent for *cart*, whose email is still to be sent."""

    cart: Cart
    sequence: uuid.UUID
    step_hours: int
    sent_at: datetime
    #: The step before it in the sequence; 0 and None for its first.
    hours_before: int
    sent_before: datetime | None
    #: Whether no step is left after this one.
    last: bool
    #: Who it was claimed for: the address may be another one by the send.
    recipient: Recipient
    #: Whether an email of the sequence left, or may have: an earlier step,
    #: or an attempt at this one that was given back. A guest's only.
    may_have_been_sent: bool

    @property
    def delivery_ref(self) -> uuid.UUID:
        """The step's delivery, the same for every attempt at it to one
        address: an account that changed its address meanwhile is written to
        at the new one, not taken for sent.

        The step is its hours. When the store changes its list between a
        failed attempt and the next one, the step then due is another
        delivery: if the first did leave, the shopper gets both."""
        return uuid.uuid5(
            self.sequence,
            f"{self.step_hours}:{optout.address_hash(self.recipient.address)}",
        )

    def _visit(self) -> CheckoutVisitQuerySet:
        return CheckoutVisit.objects.filter(
            cart_id=self.cart.pk,
            sequence=self.sequence,
            last_step_hours=self.step_hours,
            last_sent_at=self.sent_at,
        )

    def stands(self) -> bool:
        """Whether a guest's consent is still the one it was claimed under,
        read as the email is about to leave: not once they ordered, took it
        back or gave another address, which may know nothing of it yet."""
        return (
            self.cart.user_id is not None
            or self._visit().exclude(email="").exists()
        )

    def give_back(self) -> None:
        """The attempt failed in a way the next run may cure. The provider
        may have taken it all the same, so a guest's proof stays."""
        self._visit().update(
            last_step_hours=self.hours_before, last_sent_at=self.sent_before
        )

    def settle(self, *, went_out: bool) -> None:
        """The step is done with. A guest's address has served its purpose
        after the last one, and after one that could not go out: they opted
        out, or the store switched the reminder off. The proof goes with it
        only when nobody can have been written to under it."""
        if self.cart.user_id is not None:
            return
        if self.last or not went_out:
            self._visit().forget_address()
        if not went_out and not self.may_have_been_sent:
            ReminderConsent.objects.filter(sequence=self.sequence).delete()


def carts_to_check(hours: Sequence[int], now: datetime) -> list[int]:
    """The carts whose checkout is old enough for the first step and not
    past the last one."""
    return list(
        CheckoutVisit.objects.filter(
            checkout_at__lte=now - timedelta(hours=hours[0]),
            checkout_at__gt=_still_reminded_after(hours, now),
        )
        .order_by("checkout_at")
        .values_list("cart_id", flat=True)
    )


@transaction.atomic
def claim_due_reminder(
    cart_id: int, hours: Sequence[int], now: datetime
) -> DueReminder | None:
    """Spend the step due for this cart, or ``None`` when none is to go out.

    Every condition is read under the cart's row lock, the lock checkout
    takes first. A step is due when its hours are more than those of the last
    one sent in the sequence and its time is after that one's, so a list the
    store changed never sends an earlier step late. Of several due at once (a
    run that did not happen) the latest goes out alone. A step not sent
    because the cart is empty or sold out, its owner may not be written to or a
    guest does not know of their consent yet (:func:`may_be_reminded`) is not
    spent: it goes out when that changes within its catch-up time. A guest is
    reminded only at the steps they were told of (:func:`steps_for`), once each:
    a visit that would start a new sequence ends the consent instead. An order
    ends the reminders, one that waits for its payment too.
    """
    cart = (
        Cart.objects.select_for_update(of=("self",))
        .select_related("user")
        .filter(pk=cart_id)
        .first()
    )
    visit = CheckoutVisit.objects.select_for_update().filter(pk=cart_id).first()
    if cart is None or visit is None:
        return None

    hours = steps_for(visit, hours)
    if _sequence_is_over(visit, visit.checkout_at):
        if visit.told_hours:
            # The email about the consent counted one sequence.
            stop_reminding(cart)
            return None
        visit.sequence = uuid.uuid4()
        visit.last_step_hours = 0
        visit.last_sent_at = None
    due = [
        step
        for step in hours
        if step > visit.last_step_hours
        and (visit.last_sent_at or visit.checkout_at)
        < visit.checkout_at + timedelta(hours=step)
        <= now
    ]
    if not due or now >= visit.checkout_at + timedelta(
        hours=due[-1] + settings.CHECKOUT_REMINDER_CATCH_UP_HOURS
    ):
        return None

    recipient = reminder_recipient(cart)
    if recipient is None:
        return None
    if CartService.orders_awaiting_on(cart) or ordered_since(
        cart, recipient.address, visit.checkout_at
    ):
        stop_reminding(cart)
        return None
    if cart.user_id is None and not may_be_reminded(visit, now):
        return None
    if (
        cart.user_id is not None
        and visit.last_step_hours == 0
        and _reminded_lately(recipient.address, now)
    ) or not offered_lines(cart):
        return None

    reminder = DueReminder(
        cart=cart,
        sequence=visit.sequence,
        step_hours=due[-1],
        sent_at=now,
        hours_before=visit.last_step_hours,
        sent_before=visit.last_sent_at,
        last=due[-1] == hours[-1],
        recipient=recipient,
        may_have_been_sent=cart.user_id is None
        and ReminderConsent.objects.filter(sequence=visit.sequence).exists(),
    )
    if cart.user_id is None and not _spend_guest_sequence(visit, now):
        stop_reminding(cart)
        return None
    visit.last_step_hours = reminder.step_hours
    visit.last_sent_at = reminder.sent_at
    visit.save(
        update_fields=[
            "sequence",
            "last_step_hours",
            "last_sent_at",
            "updated_at",
        ]
    )
    return reminder


def _spend_guest_sequence(visit: CheckoutVisit, now: datetime) -> bool:
    """Write the proof of the consent the reminder goes out under, unless
    the address had its sequence. One address at a time: two carts can hold
    it, and two workers can reach them together. One email about the consent
    can count for both, so a reminder sent for another since it was told ends
    this one, also when the address ordered in between."""
    with held_across_calls(
        f"cart.guest_reminder:{db.connection.schema_name}:{visit.address_hash}"
    ):
        if had_its_sequence(visit.email, visit.sequence, now) or (
            visit.informed_at is not None
            and ReminderConsent.objects.filter(
                address_hash=visit.address_hash,
                last_sent_at__gt=visit.informed_at,
            )
            .exclude(sequence=visit.sequence)
            .exists()
        ):
            return False
        ReminderConsent.objects.update_or_create(
            sequence=visit.sequence,
            consented_at=visit.consented_at,
            defaults={
                "address_hash": visit.address_hash,
                "language": visit.language,
                "consent_text": visit.consent_text,
                "consent_ip": visit.consent_ip,
                "consent_user_agent": visit.consent_user_agent,
                "last_sent_at": now,
            },
        )
        return True
