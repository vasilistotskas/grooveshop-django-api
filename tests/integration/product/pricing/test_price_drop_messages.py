"""A price-drop message names the price the shop shows.

The favourites notification, the price-drop email and the target an alert
waits for all come from one save of a product. They had arithmetic of their
own, which charged VAT on the price before the markdown: a product sold at
8.93 was announced at 9.12, and an alert waiting for 9.00 stayed silent.

An old price is named only when a reduction may be announced, and then it is
the recorded prior price (Directive 98/6/EC, art. 6a), never the last price.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.core.cache import cache
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from notification.models.notification import Notification
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models.alert import ProductAlert, ProductAlertKind
from product.models.favourite import ProductFavourite
from product.models.price_spell import ProductPriceSpell
from product.models.product import Product
from product.services import ProductService
from product.tasks import (
    reevaluate_price_episodes,
    send_price_drop_notifications,
)
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from tests.utils.mail import multipart_email
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db

GUEST = "guest@example.com"

#: rate, (net, markdown %) before, (net, markdown %) after, and what a
#: customer pays after, to the cent. The products are new, so none has a
#: prior price.
PRICES = [
    pytest.param("24", ("8.00", "0"), ("8.00", "10"), "8.93", id="markdown-24"),
    pytest.param("24", ("30.00", "0"), ("30.00", "10"), "33.48", id="even-24"),
    pytest.param(
        "13", ("10.00", "10"), ("10.00", "20"), "9.04", id="deeper-13"
    ),
    pytest.param("6", ("10.00", "0"), ("10.00", "15"), "9.01", id="markdown-6"),
    pytest.param("0", ("10.00", "0"), ("10.00", "10"), "9.00", id="no-vat"),
    # 9.99 x 15% = 1.4985 and 8.49 x 24% = 2.0376: each part is rounded.
    pytest.param("24", ("9.99", "0"), ("9.99", "15"), "10.53", id="half-cents"),
    # 8.07 x 1.24 = 10.0068 and 8.06 x 1.24 = 9.9944: no markdown at all.
    pytest.param(
        "24", ("8.07", "0"), ("8.06", "0"), "9.99", id="net-price-cut"
    ),
    pytest.param("24", ("8.00", "10"), ("7.00", "10"), "7.81", id="cut-marked"),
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


def the_texts(product, new, prior=None, offer=False) -> dict[str, list[str]]:
    """The one notification about *new*, naming *prior* if there is one, and
    saying that a promotion is in it if there is an *offer*."""
    offer_en = offer_el = ""
    if offer:
        offer_en = "The price includes an offer that runs now and can end. "
        offer_el = (
            "Η τιμή περιλαμβάνει προσφορά που ισχύει τώρα και μπορεί να λήξει. "
        )
    name = product.safe_translation_getter("name", any_language=True)
    new_el = f"{new.replace('.', ',')}\xa0€"
    if prior is None:
        return {
            "en": [
                (
                    f"The price of {name} is now €{new}. {offer_en}"
                    "Check it out now!"
                )
            ],
            "el": [
                (
                    f"Η τιμή του {name} είναι τώρα {new_el}. {offer_el}"
                    "Δείτε το τώρα!"
                )
            ],
        }
    prior_el = f"{prior.replace('.', ',')}\xa0€"
    return {
        "en": [
            (
                f"The price of {name} has dropped from €{prior} to €{new}. "
                f"{offer_en}Check it out now!"
            )
        ],
        "el": [
            (
                f"Η τιμή του {name} μειώθηκε από {prior_el} σε {new_el}. "
                f"{offer_el}Δείτε το τώρα!"
            )
        ],
    }


def told() -> dict[str, list[str]]:
    return {language: messages(language) for language in ("en", "el")}


def titles() -> list[str]:
    note = Notification.objects.get()
    return [
        note.safe_translation_getter("title", language_code=language)
        for language in ("en", "el")
    ]


def offered_for(product, days) -> None:
    """As if its price so far had begun *days* ago, and the ones before it
    had ended then."""
    began = timezone.now() - timedelta(days=days)
    spells = ProductPriceSpell.objects.filter(product=product)
    spells.filter(valid_to__gt=began).update(valid_to=began)
    spells.filter(valid_to=None).update(valid_from=began)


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


@pytest.mark.parametrize(("rate", "before", "after", "new"), PRICES)
def test_the_messages_name_the_price_paid(save, rate, before, after, new):
    product = make_product(rate, *before)
    favour(product)
    alert = wait_for(product, new)

    save(product, price=Decimal(after[0]), discount_percent=Decimal(after[1]))

    fresh = Product.objects.get(pk=product.pk)
    assert fresh.effective_price == fresh.final_price.amount == Decimal(new)
    assert told() == the_texts(product, new)
    assert titles() == ["New Price", "Νέα Τιμή"]
    [email] = mail.outbox
    assert email.to == [GUEST]
    assert f"New price: €{new}\n" in email.body
    alert.refresh_from_db()
    assert alert.is_active is False


@pytest.mark.parametrize(("rate", "before", "after", "new"), PRICES)
def test_a_target_a_cent_below_the_price_paid_goes_on_waiting(
    save, rate, before, after, new
):
    product = make_product(rate, *before)
    alert = wait_for(product, str(Decimal(new) - Decimal("0.01")))

    save(product, price=Decimal(after[0]), discount_percent=Decimal(after[1]))

    assert mail.outbox == []
    alert.refresh_from_db()
    assert alert.is_active is True


def test_a_live_promotion_is_in_the_price(save):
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

    assert told() == the_texts(product, "4.34", offer=True)
    assert (
        "New price: €4.34\n"
        "The price includes an offer that runs now and can end.\n"
    ) in mail.outbox[0].body
    alert.refresh_from_db()
    assert alert.is_active is False


def test_a_lower_vat_rate_on_the_product_is_a_lower_price(save):
    product = make_product("24", "10.00", "0")
    favour(product)

    save(product, vat=Vat.objects.get_or_create(value=Decimal(13))[0])

    assert told() == the_texts(product, "11.30")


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

    assert told() == the_texts(product, "8.93")


LOWEST = {
    "en": "Lowest price of the 30 days before the reduction: €{}\n",
    "el": "Χαμηλότερη τιμή των 30 ημερών πριν από τη μείωση: {}\xa0€\n",
}


@pytest.mark.parametrize("language", ["en", "el"])
def test_a_reduction_names_its_prior_price_not_the_last_one(save, language):
    """9.92 for a month, 12.40 for the last days, then 10% off 12.40."""
    product = make_product("24", "8.00", "0")
    offered_for(product, 40)
    save(product, price=Decimal("10.00"))
    offered_for(product, 5)
    favour(product)
    alert = wait_for(product, "100.00")
    ProductAlert.objects.filter(pk=alert.pk).update(language_code=language)

    save(product, price=Decimal("8.00"), discount_percent=Decimal(10))

    fresh = Product.objects.get(pk=product.pk)
    assert (fresh.prior_price, fresh.effective_price) == (
        Decimal("9.92"),
        Decimal("8.93"),
    )
    assert told() == the_texts(product, "8.93", prior="9.92")
    assert titles() == ["Price Drop!", "Μείωση Τιμής!"]
    [email] = mail.outbox
    [html] = [body for body, _type in multipart_email(email).alternatives]
    prior = {"en": "9.92", "el": "9,92"}[language]
    assert LOWEST[language].format(prior) in email.body
    assert LOWEST[language].partition(":")[0] in html
    assert "12.40" not in email.body + html
    assert "12,40" not in email.body + html


@pytest.mark.parametrize(
    ("days", "changes", "new"),
    [
        # Below the last price, not below the lowest of the 30 days.
        (5, {"discount_percent": Decimal(10)}, "11.16"),
        # A lower net price is no reduction to announce.
        (5, {"price": Decimal("7.00")}, "8.68"),
        # Under one percent, which no page announces either.
        (
            40,
            {"price": Decimal("10.00"), "discount_percent": Decimal("0.5")},
            "12.34",
        ),
    ],
    ids=["above-the-lowest", "net-price-cut", "under-one-percent"],
)
def test_a_drop_that_may_not_be_announced_names_the_new_price_alone(
    save, days, changes, new
):
    product = make_product("24", "8.00", "0")
    offered_for(product, 80)
    save(product, price=Decimal("10.00"))
    offered_for(product, days)
    favour(product)
    alert = wait_for(product, "100.00")

    save(product, **changes)

    assert told() == the_texts(product, new)
    [email] = mail.outbox
    [html] = [body for body, _type in multipart_email(email).alternatives]
    assert isinstance(html, str)
    for text in (email.subject, email.body, html):
        assert "12.40" not in text
        assert "9.92" not in text
        assert "price drop" not in text.lower()
        assert "dropped" not in text.lower()
    alert.refresh_from_db()
    assert alert.is_active is False


def test_a_price_changed_before_the_message_names_no_prior_price():
    """The message queued for one price is sent after the next was saved."""
    product = make_product("24", "8.00", "0")
    offered_for(product, 40)
    product.discount_percent = Decimal(20)
    product.save()
    assert Product.objects.get(pk=product.pk).prior_price == Decimal("9.92")
    favour(product)

    send_price_drop_notifications(product_id=product.pk, new_price=8.93)

    assert told() == the_texts(product, "8.93")
