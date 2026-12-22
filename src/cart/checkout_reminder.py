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

A step is spent under the cart's lock before its email is sent, so two
workers never send it twice, and an order being placed on the cart at that
moment is waited for and then seen.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from cart.models import Cart, CartItem, CheckoutVisit
from cart.services import CartService
from core import store_settings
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

REMINDER_EMAIL = "cart.checkout_abandoned"
HOURS_SETTING = "CHECKOUT_ABANDONMENT_REMINDER_HOURS"

#: A week later the shopper has moved on, and more than a few reminders
#: about one cart is harassment.
MAX_REMINDER_HOURS = 7 * 24
MAX_REMINDERS = 5

#: A shopper who comes back to the checkout within a day of a reminder
#: continues the sequence it belongs to; only a later visit starts a new one.
#: Without it a shopper who follows the link and leaves again would be
#: reminded from the first step each time.
SEQUENCE_REST = timedelta(days=1)


def validate_reminder_hours_setting(value: object) -> bool:
    """django-extra-settings validator for
    ``CHECKOUT_ABANDONMENT_REMINDER_HOURS``: whole hours after the checkout,
    each later than the one before. An empty list sends no reminder."""
    return (
        isinstance(value, list)
        and len(value) <= MAX_REMINDERS
        and all(
            isinstance(hours, int)
            and not isinstance(hours, bool)
            and 1 <= hours <= MAX_REMINDER_HOURS
            for hours in value
        )
        and value == sorted(set(value))
    )


def reminder_hours() -> list[int]:
    """The store's reminder steps, in hours after the checkout."""
    return store_settings.store_setting(HOURS_SETTING)


def _still_reminded_after(hours: Sequence[int], now: datetime) -> datetime:
    """A checkout left before this moment gets no reminder any more: every
    step is past its catch-up time."""
    if not hours:
        return now
    return now - (
        timedelta(hours=hours[-1])
        + timedelta(hours=settings.CHECKOUT_REMINDER_CATCH_UP_HOURS)
    )


def note_checkout_visit(cart: Cart) -> None:
    """Record that *cart* is at the checkout now. A guest's only when they
    asked to be reminded: there is nothing to keep about anybody else."""
    now = timezone.now()
    if cart.user_id is None:
        CheckoutVisit.objects.filter(cart=cart).update(
            checkout_at=now, updated_at=now
        )
        return
    if not reminder_hours():
        return
    CheckoutVisit.objects.bulk_create(
        [CheckoutVisit(cart=cart, checkout_at=now)],
        update_conflicts=True,
        unique_fields=["cart"],
        update_fields=["checkout_at", "updated_at"],
    )


def _reminders_are_sent() -> bool:
    """Whether the store sends reminders at all: it has a step, and did not
    switch the email off."""
    return bool(reminder_hours()) and (
        REMINDER_EMAIL not in email_send.switched_off_keys()
    )


@transaction.atomic
def remind_guest(
    cart: Cart, *, email: str, consent_text: str, language: str
) -> bool:
    """The guest at the checkout of *cart* ticked the marketing box: keep
    the address and the consent, for the reminders alone.

    Nothing is kept, and what was is deleted, when no reminder could go to
    the address: the store sends none, or its owner opted out, which a new
    tick does not lift. The caller answers the same either way, or the
    answer would tell who opted out.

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
    if not _reminders_are_sent() or optout.is_opted_out(
        email, registry.get(REMINDER_EMAIL)
    ):
        end_reminders(locked)
        return True
    now = timezone.now()
    CheckoutVisit.objects.update_or_create(
        cart=locked,
        defaults={
            "checkout_at": now,
            "email": email,
            "language": language,
            "consent_text": consent_text,
            "consented_at": now,
        },
    )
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
    """Whether a reminder about any cart left for *address* within
    ``SEQUENCE_REST``."""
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


@dataclass(frozen=True, slots=True)
class DueReminder:
    """A step spent for *cart*, whose email is still to be sent."""

    cart: Cart
    steps_sent: int
    sent_at: datetime
    steps_before: int
    sent_before: datetime | None
    #: Whether no step is left after this one.
    last: bool

    def _visit(self) -> QuerySet[CheckoutVisit]:
        return CheckoutVisit.objects.filter(
            cart_id=self.cart.pk,
            steps_sent=self.steps_sent,
            last_sent_at=self.sent_at,
        )

    def give_back(self) -> None:
        """The email did not leave: the next run may send this step."""
        self._visit().update(
            steps_sent=self.steps_before, last_sent_at=self.sent_before
        )

    def settle(self, *, went_out: bool) -> None:
        """The step is done with. A guest's address and consent have served
        their purpose after the last one, and after one that could not go
        out: they opted out, or the store switched the reminder off."""
        if self.cart.user_id is None and (self.last or not went_out):
            self._visit().delete()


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
    takes first. Of several steps due at once (a run that did not happen)
    one email goes out and all are spent. A step not sent because the cart
    is empty, sold out, waiting for its order's payment or its owner may not
    be written to is not spent: it goes out when that changes within its
    catch-up time.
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

    already = visit.steps_sent
    if (
        visit.last_sent_at is not None
        and visit.checkout_at > visit.last_sent_at + SEQUENCE_REST
    ):
        already = 0
    due_since = [
        due_at
        for step in hours
        if (due_at := visit.checkout_at + timedelta(hours=step)) <= now
    ]
    if len(due_since) <= already or now >= due_since[-1] + timedelta(
        hours=settings.CHECKOUT_REMINDER_CATCH_UP_HOURS
    ):
        return None

    recipient = reminder_recipient(cart)
    if recipient is None:
        return None
    if _ordered_since(cart, recipient.address, visit.checkout_at):
        end_reminders(cart)
        return None
    if (
        CartService.orders_awaiting_on(cart)
        or (already == 0 and _reminded_lately(recipient.address, now))
        or not offered_lines(cart)
    ):
        return None

    due = DueReminder(
        cart=cart,
        steps_sent=len(due_since),
        sent_at=now,
        steps_before=visit.steps_sent,
        sent_before=visit.last_sent_at,
        last=len(due_since) == len(hours),
    )
    visit.steps_sent = due.steps_sent
    visit.last_sent_at = due.sent_at
    visit.save(update_fields=["steps_sent", "last_sent_at", "updated_at"])
    return due
