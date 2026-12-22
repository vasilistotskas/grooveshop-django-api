"""A shopper who left the checkout, for tests of the reminder."""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone
from extra_settings.models import Setting

from cart.checkout_reminder import HOURS_SETTING
from cart.factories.item import CartItemFactory
from cart.models import Cart, CheckoutVisit
from product.factories.product import ProductFactory
from user.factories.subscription import SubscriptionTopicFactory
from user.models.subscription import SubscriptionTopic, UserSubscription


def set_reminder_hours(*hours: int) -> None:
    """The store's reminder steps."""
    Setting.objects.update_or_create(
        name=HOURS_SETTING,
        defaults={"value_type": "json", "value_json": list(hours)},
    )


def subscribed_to_newsletter(user) -> UserSubscription:
    """*user* asked for the newsletter: marketing to them is allowed."""
    return UserSubscription.objects.create(
        user=user,
        topic=SubscriptionTopicFactory(
            category=SubscriptionTopic.TopicCategory.NEWSLETTER,
            is_default=False,
        ),
        status=UserSubscription.SubscriptionStatus.ACTIVE,
    )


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
