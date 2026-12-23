"""A shopper who left the checkout, for tests of the reminder."""

from __future__ import annotations

from datetime import datetime, timedelta

from django.core import mail
from django.utils import timezone
from extra_settings.models import Setting
from rest_framework.test import APIClient

from cart.factories.item import CartItemFactory
from cart.models import Cart, CheckoutVisit, ReminderConsent
from cart.reminder_switch import HOURS_SETTING, reminder_hours
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory

URL = "/api/v1/cart/checkout-reminder"
ADDRESS = "guest@example.com"
SENTENCE = "Send me news, offers and a reminder about my cart by email."


def set_reminder_hours(*hours: int) -> None:
    """The store's reminder steps."""
    Setting.objects.update_or_create(
        name=HOURS_SETTING,
        defaults={"value_type": "json", "value_json": list(hours)},
    )


def past_order(user, **fields) -> None:
    """An order *user* placed a month ago, to be paid to the courier."""
    order = OrderFactory(
        num_order_items=0,
        user=user,
        email=user.email,
        pay_way=PayWayFactory(settlement=PaySettlement.COURIER_CASH),
    )
    Order.objects.filter(pk=order.pk).update(
        created_at=timezone.now() - timedelta(days=30), **fields
    )
    mail.outbox.clear()


def bought_before(user) -> None:
    """*user* is a customer of the store: marketing to them is allowed."""
    past_order(
        user,
        status=OrderStatus.COMPLETED,
        payment_status=PaymentStatus.COMPLETED,
    )


def guest_bought(address: str) -> None:
    """A guest made a completed purchase with *address*."""
    OrderFactory(
        num_order_items=0,
        user=None,
        email=address,
        pay_way=PayWayFactory(settlement=PaySettlement.COURIER_CASH),
        status=OrderStatus.COMPLETED,
        payment_status=PaymentStatus.COMPLETED,
    )
    mail.outbox.clear()


def left_checkout(
    cart: Cart,
    *,
    hours_ago: float = 3,
    now: datetime | None = None,
    product=None,
) -> CheckoutVisit:
    """*cart* was at the checkout *hours_ago* and holds a line the shopper
    can still order (*product*, else one in stock)."""
    if not cart.items.exists():
        CartItemFactory(
            cart=cart,
            product=product
            or ProductFactory(
                active=True, stock=5, num_images=0, num_reviews=0
            ),
            quantity=1,
        )
    visit, _created = CheckoutVisit.objects.update_or_create(
        cart=cart,
        defaults={
            "checkout_at": (now or timezone.now()) - timedelta(hours=hours_ago)
        },
    )
    return visit


def tick(cart: Cart, client: APIClient | None = None, **changes):
    """The guest of *cart* ticks the checkout's box."""
    return (client or APIClient()).post(
        URL,
        {
            "email": ADDRESS,
            "consent": True,
            "consentText": SENTENCE,
            **changes,
        },
        format="json",
        HTTP_X_CART_ID=str(cart.uuid),
        HTTP_X_LANGUAGE="en",
    )


def untick(cart: Cart, client: APIClient | None = None):
    return (client or APIClient()).delete(URL, HTTP_X_CART_ID=str(cart.uuid))


def told_of_consent(visit: CheckoutVisit, *, hours_ago: float = 12) -> None:
    """The email that tells the guest of *visit* they agreed left then, with
    the steps the store has now."""
    visit.informed_at = timezone.now() - timedelta(hours=hours_ago)
    visit.told_hours = reminder_hours()
    CheckoutVisit.objects.filter(pk=visit.pk).update(
        informed_at=visit.informed_at, told_hours=visit.told_hours
    )


def assert_only_the_tick_is_kept(cart: Cart) -> None:
    """The visit of *cart* says that the box was ticked, and nothing about
    the address or whoever typed it."""
    kept = CheckoutVisit.objects.filter(cart=cart).values().get()
    assert kept["consented_at"] is not None
    assert {
        name: kept[name]
        for name in (
            "email",
            "address_hash",
            "language",
            "consent_text",
            "consent_ip",
            "consent_user_agent",
            "last_step_hours",
            "last_sent_at",
            "informed_at",
            "told_hours",
        )
    } == {
        "email": "",
        "address_hash": "",
        "language": "",
        "consent_text": "",
        "consent_ip": None,
        "consent_user_agent": "",
        "last_step_hours": 0,
        "last_sent_at": None,
        "informed_at": None,
        "told_hours": [],
    }
    assert not ReminderConsent.objects.filter(
        sequence=kept["sequence"]
    ).exists()
