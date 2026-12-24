"""What a shopper's back-in-stock notification says: that the product is
available again, and nothing about how long it will be.
"""

from __future__ import annotations

import pytest

from notification.models import Notification
from product.factories.favourite import ProductFavouriteFactory
from product.factories.product import ProductFactory
from product.tasks import notify_back_in_stock_favourites_live
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def test_the_notification_says_only_that_the_product_is_back():
    product = ProductFactory(stock=5, num_images=0, num_reviews=0)
    for code in ("el", "en"):
        product.set_current_language(code)
        product.name = "Mug"
    product.save()
    ProductFavouriteFactory(
        product=product, user=UserAccountFactory(num_addresses=0)
    )

    notify_back_in_stock_favourites_live.apply(args=[product.pk]).get()

    [notification] = Notification.objects.all()
    messages = {
        t.language_code: t.message for t in notification.translations.all()
    }
    assert messages == {
        "el": "Το Mug είναι ξανά διαθέσιμο.",
        "en": "Mug is available again.",
    }
