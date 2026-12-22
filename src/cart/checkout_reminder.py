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
here, or with recorded consent (an active newsletter subscription); a guest
gets it only by ticking the checkout's marketing box
(``POST /cart/checkout-reminder``), and nobody else does. ``EmailOptOut``
wins over all of it, in ``send_email``.

Nobody confirms the address a guest types, so a reminder can reach somebody
who never visited the store. What bounds that: one sequence per address in
``GUEST_SEQUENCE_REST`` unless it ordered since, the endpoint's throttle, and
an email that says why it came and how to stop it.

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

from cart.models import (
    Cart,
    CartItem,
    CheckoutVisit,
    ReminderConsent,
)
from cart.services import CartService
from core import store_settings
from core.db.locks import held_across_calls
from emails import optout
from emails import send as email_send
from emails.models import EmailLog
from emails.recipients import Recipient, customer_of
from emails.registry import registry
from emails.status import NOT_SENT
from order.inventory.reservations import StockReservations
from order.models.order import Order
from tenant import features
from user.models.account import UserAccount
from user.models.subscription import SubscriptionTopic, UserSubscription

logger = logging.getLogger(__name__)

REMINDER_EMAIL = "cart.checkout_abandoned"
HOURS_SETTING = "CHECKOUT_ABANDONMENT_REMINDER_HOURS"

#: A shopper who comes back to the checkout within a day of a reminder
#: continues the sequence it belongs to; only a later visit starts a new one.
#: Without it a shopper who follows the link and leaves again would be
#: reminded from the first step each time.
SEQUENCE_REST = timedelta(days=1)

#: How long an address a guest typed waits for another sequence, unless it
#: ordered since; and how long the proof of its consent, which says so, is
#: kept: as long as the newsletter keeps a sign-up nobody confirmed.
GUEST_SEQUENCE_REST = timedelta(days=30)

#: The checkout asks for a quote on every change: one visit is written this
#: often at most, so a step can be this much early.
VISIT_RESOLUTION = timedelta(minutes=5)

#: The longest a quote may wait for the visit's row.
VISIT_LOCK_TIMEOUT_MS = 100


def reminder_hours() -> list[int]:
    """The store's reminder steps, in hours after the checkout."""
    return store_settings.store_setting(HOURS_SETTING)


def reminded_for(hours: Sequence[int]) -> timedelta:
    """How long after the checkout a reminder can still go out: the last
    step's hours and its catch-up time. What is kept for the reminders is
    kept no longer (``ended_visits``), and the privacy policy says so
    (``page_config.legal_disclosures``)."""
    return timedelta(
        hours=hours[-1] + settings.CHECKOUT_REMINDER_CATCH_UP_HOURS
    )


def _still_reminded_after(hours: Sequence[int], now: datetime) -> datetime:
    """A checkout left before this moment gets no reminder any more: every
    step is past its catch-up time."""
    if not hours:
        return now
    return now - reminded_for(hours)


def reminders_are_sent() -> bool:
    """Whether the store sends reminders at all: it has a step, its cart is
    on and it did not switch the email off. The storefront reads the answer
    as ``TenantConfig.preferences.checkoutReminders``."""
    return bool(reminder_hours()) and email_send.is_type_on(REMINDER_EMAIL)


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

    Nothing is kept, and what was is deleted, when no reminder could go to
    the address: the store sends none, its owner opted out (which a new tick
    does not lift), it had its sequence (``GUEST_SEQUENCE_REST``), or the
    cart's order waits for its payment. The caller answers the same either
    way, or the answer would tell about the address.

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
    visit = CheckoutVisit.objects.filter(cart=locked).first() or CheckoutVisit(
        cart=locked
    )
    if visit.address_hash != hashed:
        # Another address starts a sequence of its own.
        visit.address_hash = hashed
        visit.sequence = uuid.uuid4()
        visit.last_step_hours = 0
        visit.last_sent_at = None
    if (
        not reminders_are_sent()
        or optout.is_opted_out(consent.email, registry.get(REMINDER_EMAIL))
        or _had_its_sequence(consent.email, visit.sequence, timezone.now())
        or CartService.orders_awaiting_on(locked)
    ):
        end_reminders(locked)
        return True
    visit.checkout_at = visit.consented_at = timezone.now()
    visit.email = consent.email
    visit.language = consent.language
    visit.consent_text = consent.text
    visit.consent_ip = consent.ip
    visit.consent_user_agent = consent.user_agent[
        : CheckoutVisit._meta.get_field("consent_user_agent").max_length
    ]
    visit.save()
    return True


def end_reminders(cart: Cart) -> None:
    """Forget the checkout of *cart*, a guest's address and consent with it:
    the cart became an order (called in the order's transaction, under the
    cart's lock), or the guest took the consent back."""
    CheckoutVisit.objects.filter(cart=cart).delete()


def ended_visits() -> QuerySet[CheckoutVisit]:
    """The visits no reminder can follow any more: every step is past its
    catch-up time, or the store sends none."""
    return CheckoutVisit.objects.filter(
        checkout_at__lte=_still_reminded_after(reminder_hours(), timezone.now())
    )


def expired_consents() -> QuerySet[ReminderConsent]:
    """The proofs whose ``GUEST_SEQUENCE_REST`` is over."""
    return ReminderConsent.objects.filter(
        last_sent_at__lte=timezone.now() - GUEST_SEQUENCE_REST
    )


def forget_guest(address_hash: str) -> None:
    """The owner of the address opted out: no reminder will need it."""
    CheckoutVisit.objects.filter(address_hash=address_hash).delete()


def _may_be_marketed_to(user: UserAccount) -> bool:
    """Whether the law lets the store send *user* marketing email: a
    customer who bought here, or one who asked for the newsletter."""
    return (
        Order.objects.purchased().filter(user=user).exists()
        or UserSubscription.objects.filter(
            user=user,
            status=UserSubscription.SubscriptionStatus.ACTIVE,
            topic__category=SubscriptionTopic.TopicCategory.NEWSLETTER,
        ).exists()
    )


def reminder_recipient(cart: Cart) -> Recipient | None:
    """Who a reminder about *cart* may be sent to, ``None`` when nobody."""
    user = cart.user
    if user is None:
        visit = (
            CheckoutVisit.objects.filter(cart=cart).exclude(email="").first()
        )
        if visit is None:
            return None
        return Recipient(address=visit.email, language=visit.language)
    if (
        not user.email
        or not features.feature_on("customer_accounts")
        or not _may_be_marketed_to(user)
    ):
        return None
    return customer_of(user)


def offered_lines(cart: Cart) -> list[CartItem]:
    """The lines of *cart* the shopper could order now, in the active
    language (parler fixes a product's language when it is loaded): a
    product withdrawn or short of stock is not offered back."""
    return [
        line
        for line in cart.items.select_related("product").prefetch_related(
            "product__translations"
        )
        if line.product.is_purchasable
        and StockReservations.get_available_stock(
            line.product_id, exclude_session_id=str(cart.uuid)
        )
        >= line.quantity
    ]


def _ordered_since(cart: Cart, address: str, since: datetime) -> bool:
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


def _had_its_sequence(address: str, sequence: uuid.UUID, now: datetime) -> bool:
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
    address_hash: str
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
            self.sequence, f"{self.step_hours}:{self.address_hash}"
        )

    def _visit(self) -> QuerySet[CheckoutVisit]:
        return CheckoutVisit.objects.filter(
            cart_id=self.cart.pk,
            sequence=self.sequence,
            last_step_hours=self.step_hours,
            last_sent_at=self.sent_at,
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
            self._visit().delete()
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
    because the cart is empty, sold out or its owner may not be written to is
    not spent: it goes out when that changes within its catch-up time. An
    order ends the reminders, one that waits for its payment too.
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

    if (
        visit.last_sent_at is not None
        and visit.checkout_at > visit.last_sent_at + SEQUENCE_REST
    ):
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
    if CartService.orders_awaiting_on(cart) or _ordered_since(
        cart, recipient.address, visit.checkout_at
    ):
        end_reminders(cart)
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
        address_hash=optout.address_hash(recipient.address),
        may_have_been_sent=cart.user_id is None
        and ReminderConsent.objects.filter(sequence=visit.sequence).exists(),
    )
    if cart.user_id is None and not _spend_guest_sequence(visit, now):
        end_reminders(cart)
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
    it, and two workers can reach them together."""
    with held_across_calls(
        f"cart.guest_reminder:{db.connection.schema_name}:{visit.address_hash}"
    ):
        if _had_its_sequence(visit.email, visit.sequence, now):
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
