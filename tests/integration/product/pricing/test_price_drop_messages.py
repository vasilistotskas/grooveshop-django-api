"""A price-drop message names the price the shop shows.

The favourites notification, the price-drop email and the target an alert
waits for all come from one save of a product. They had arithmetic of their
own, which charged VAT on the price before the markdown: a product sold at
8.93 was announced at 9.12, and an alert waiting for 9.00 stayed silent.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.core import mail
from django.core.cache import cache
from djmoney.money import Money
from extra_settings.models import Setting

from notification.models.notification import Notification
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models.alert import ProductAlert, ProductAlertKind
from product.models.favourite import ProductFavourite
from product.models.product import Product
from product.services import ProductService
from product.tasks import reevaluate_price_episodes
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db

GUEST = "guest@example.com"

#: rate, (net, markdown %) before, (net, markdown %) after, and what a
#: customer pays before and after, to the cent.
PRICES = [
    pytest.param(
        "24", ("8.00", "0"), ("8.00", "10"), "9.92", "8.93", id="markdown-24"
    ),
    pytest.param(
        "24", ("30.00", "0"), ("30.00", "10"), "37.20", "33.48", id="even-24"
    ),
    pytest.param(
        "13", ("10.00", "10"), ("10.00", "20"), "10.17", "9.04", id="deeper-13"
    ),
    pytest.param(
        "6", ("10.00", "0"), ("10.00", "15"), "10.60", "9.01", id="markdown-6"
    ),
    pytest.param(
        "0", ("10.00", "0"), ("10.00", "10"), "10.00", "9.00", id="no-vat"
    ),
    # 9.99 x 15% = 1.4985 and 8.49 x 24% = 2.0376: each part is rounded.
    pytest.param(
        "24", ("9.99", "0"), ("9.99", "15"), "12.39", "10.53", id="half-cents"
    ),
    # 8.07 x 1.24 = 10.0068 and 8.06 x 1.24 = 9.9944: no markdown at all.
    pytest.param(
        "24", ("8.07", "0"), ("8.06", "0"), "10.01", "9.99", id="net-price-cut"
    ),
    pytest.param(
        "24", ("8.00", "10"), ("7.00", "10"), "8.93", "7.81", id="cut-marked"
    ),
]


@pytest.fixture(autouse=True)
def promotions_on(monkeypatch):
    original = Setting.get.__func__

    def _get(cls, key, default=None):
        if key == "PROMOTIONS_ENABLED":
            return True
        return original(cls, key, default)

    monkeypatch.setattr(Setting, "get", classmethod(_get))
    cache.clear()
    yield
    cache.clear()


def make_product(rate, net, markdown) -> Product:
    return ProductFactory(
        active=True,
        category=ProductCategoryFactory(),
        vat=Vat.objects.get_or_create(value=Decimal(rate))[0],
        price=Decimal(net),
        discount_percent=Decimal(markdown),
        num_images=0,
        num_reviews=0,
    )


def favour(product) -> None:
    ProductFavourite.objects.create(
        user=UserAccountFactory(num_addresses=0), product=product
    )


def wait_for(product, target) -> ProductAlert:
    return ProductAlert.objects.create(
        kind=ProductAlertKind.PRICE_DROP,
        product=product,
        email=GUEST,
        language_code="en",
        target_price=Money(target, "EUR"),
    )


def messages(language) -> list[str]:
    return [
        note.safe_translation_getter("message", language_code=language)
        for note in Notification.objects.order_by("pk")
    ]


def greek(amount) -> str:
    return amount.replace(".", ",")


@pytest.fixture
def save(django_capture_on_commit_callbacks):
    """Save a change and run what it queued."""

    def _save(product, **changes):
        mail.outbox.clear()
        for name, value in changes.items():
            setattr(product, name, value)
        with django_capture_on_commit_callbacks(execute=True):
            product.save()

    return _save


@pytest.mark.parametrize(("rate", "before", "after", "old", "new"), PRICES)
def test_the_messages_name_the_price_paid(save, rate, before, after, old, new):
    product = make_product(rate, *before)
    favour(product)
    alert = wait_for(product, new)

    save(product, price=Decimal(after[0]), discount_percent=Decimal(after[1]))

    fresh = Product.objects.get(pk=product.pk)
    assert fresh.effective_price == fresh.final_price.amount == Decimal(new)
    name = fresh.safe_translation_getter("name", any_language=True)
    assert messages("en") == [
        (
            f"The price of {name} has dropped from €{old} to €{new}. "
            "Check it out now!"
        )
    ]
    assert messages("el") == [
        (
            f"Η τιμή του {name} μειώθηκε από {greek(old)}\xa0€ "
            f"σε {greek(new)}\xa0€. Δείτε το τώρα!"
        )
    ]
    [email] = mail.outbox
    assert email.to == [GUEST]
    assert f"New price: €{new}\n" in email.body
    alert.refresh_from_db()
    assert alert.is_active is False


@pytest.mark.parametrize(("rate", "before", "after", "old", "new"), PRICES)
def test_a_target_a_cent_below_the_price_paid_goes_on_waiting(
    save, rate, before, after, old, new
):
    product = make_product(rate, *before)
    alert = wait_for(product, str(Decimal(new) - Decimal("0.01")))

    save(product, price=Decimal(after[0]), discount_percent=Decimal(after[1]))

    assert mail.outbox == []
    alert.refresh_from_db()
    assert alert.is_active is True


def test_a_live_promotion_is_in_both_prices(save):
    product = make_product("24", "8.00", "0")
    promotion = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        target_scope=TargetScope.PRODUCTS,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(50),
        is_active=True,
    )
    promotion.products.add(product)
    reevaluate_price_episodes()
    favour(product)
    alert = wait_for(product, "4.96")

    # A drop the promotion made is recorded, and told to nobody.
    product.refresh_from_db()
    assert product.effective_price == Decimal("4.96")
    assert messages("en") == []

    save(product, price=Decimal("7.00"))

    name = product.safe_translation_getter("name", any_language=True)
    assert messages("en") == [
        (
            f"The price of {name} has dropped from €4.96 to €4.34. "
            "Check it out now!"
        )
    ]
    assert "New price: €4.34\n" in mail.outbox[0].body
    alert.refresh_from_db()
    assert alert.is_active is False


def test_a_lower_vat_rate_on_the_product_is_a_lower_price(save):
    product = make_product("24", "10.00", "0")
    favour(product)

    save(product, vat=Vat.objects.get_or_create(value=Decimal(13))[0])

    name = product.safe_translation_getter("name", any_language=True)
    assert messages("en") == [
        (
            f"The price of {name} has dropped from €12.40 to €11.30. "
            "Check it out now!"
        )
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"price": Decimal("9.00")},
        {"discount_percent": Decimal(0)},
        {"stock": 3},
        # Another split of the same price: 6.40 net x 1.24 = 7.94.
        {"price": Decimal("6.40"), "discount_percent": Decimal(0)},
    ],
    ids=["price-up", "markdown-off", "stock", "same-price"],
)
def test_a_price_that_did_not_fall_tells_nobody(save, changes):
    product = make_product("24", "8.00", "20")
    favour(product)
    alert = wait_for(product, "100.00")

    save(product, **changes)

    assert messages("en") == []
    assert mail.outbox == []
    alert.refresh_from_db()
    assert alert.is_active is True


def test_the_bulk_discount_tells_the_price_paid(
    django_capture_on_commit_callbacks,
):
    product = make_product("24", "8.00", "0")
    favour(product)

    with django_capture_on_commit_callbacks(execute=True):
        ProductService.set_discount(
            Product.objects.filter(pk=product.pk), Decimal(10)
        )

    name = product.safe_translation_getter("name", any_language=True)
    assert messages("en") == [
        (
            f"The price of {name} has dropped from €9.92 to €8.93. "
            "Check it out now!"
        )
    ]
