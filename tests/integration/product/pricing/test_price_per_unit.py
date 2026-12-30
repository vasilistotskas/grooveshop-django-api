"""Every place that offers a price has its price per unit beside it, worked
out from that very price (Directive 98/6/EC, art. 3 and 4)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting
from rest_framework.test import APIClient

from cart.factories import CartFactory
from cart.models import CartItem
from cart.serializers.item import CartItemSerializer
from notification.models.notification import Notification
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.factories.variant_group import ProductVariantGroupFactory
from product.models.alert import ProductAlert, ProductAlertKind
from product.models.favourite import ProductFavourite
from product.models.price_spell import ProductPriceSpell
from product.models.product import Product
from product.models.translation import ProductTranslation
from product.serializers.product import ProductWriteSerializer
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from search.serializers import ProductTranslationSerializer
from tests.utils.mail import multipart_email
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db


@pytest.fixture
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


def bottle(**fields) -> Product:
    """750 ml for 7.50 with VAT: 10.00 a litre."""
    return ProductFactory(
        **{
            "active": True,
            "stock": 5,
            "category": ProductCategoryFactory(),
            "vat": Vat.objects.get_or_create(value=Decimal(25))[0],
            "price": Decimal("6.00"),
            "discount_percent": Decimal(0),
            "net_quantity": Decimal(750),
            "net_quantity_unit": "ml",
            "num_images": 0,
            "num_reviews": 0,
            **fields,
        }
    )


def reduced(product: Product) -> Product:
    """On sale at its price for 60 days, then 20% off: 6.00, 8.00 a litre."""
    ProductPriceSpell.objects.filter(product=product).update(
        valid_from=timezone.now() - timedelta(days=60)
    )
    product.discount_percent = Decimal(20)
    product.save()
    return Product.objects.get(pk=product.pk)


REDUCED = {
    "amount": 8.0,
    "priorAmount": 10.0,
    "per": "l",
    "quantity": 750.0,
    "unit": "ml",
}


def answer(name: str, **kwargs):
    response = APIClient().get(reverse(name, kwargs=kwargs or None))
    assert response.status_code == 200
    return response.json()


def test_the_page_the_card_and_the_feed_have_it():
    product = reduced(bottle())

    page = answer("product-detail", pk=product.pk)
    [card] = answer("product-list")["results"]
    [item] = answer("product-feed")["results"]

    assert [
        (row["effectivePrice"], row["priorPrice"], row["pricePerUnit"])
        for row in (page, card, item)
    ] == [(6.0, 7.5, REDUCED)] * 3


def test_a_variant_has_it():
    group = ProductVariantGroupFactory()
    product = reduced(bottle(variant_group=group))
    bottle(variant_group=group, net_quantity=None, net_quantity_unit="")

    found = answer("product-variants", pk=product.pk)["variants"]

    by_id = {row["id"]: row["pricePerUnit"] for row in found}
    assert len(by_id) == 2
    assert by_id.pop(product.pk) == REDUCED
    assert list(by_id.values()) == [None]


def test_a_store_that_sells_by_the_piece_sees_null():
    product = bottle(net_quantity=None, net_quantity_unit="")

    assert answer("product-detail", pk=product.pk)["pricePerUnit"] is None
    assert answer("product-list")["results"][0]["pricePerUnit"] is None


def test_a_search_hit_has_it():
    product = reduced(bottle())
    [hit] = ProductTranslation.get_search_result_queryset().filter(
        master=product, language_code="en"
    )

    found = ProductTranslationSerializer(hit).data["price_per_unit"]

    assert (found["amount"], found["prior_amount"], found["per"]) == (
        Decimal("8.00"),
        Decimal("10.00"),
        "l",
    )


def test_a_promotion_in_the_price_is_in_it(promotions_on):
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(50),
        target_scope=TargetScope.ORDER,
    )
    product = bottle()

    found = answer("product-detail", pk=product.pk)

    assert (found["effectivePrice"], found["pricePerUnit"]["amount"]) == (
        3.75,
        5.0,
    )


def test_a_cart_line_has_that_of_the_price_of_the_line():
    made = CartItem.objects.create(
        cart=CartFactory(num_cart_items=0), product=bottle(), quantity=3
    )

    found = CartItemSerializer(CartItem.objects.get(pk=made.pk)).data

    assert found["final_price"] == Decimal("7.50")
    assert found["price_per_unit"]["amount"] == Decimal("10.00")


@pytest.mark.parametrize(
    ("fields", "wrong"),
    [
        ({"net_quantity": Decimal(5)}, "net_quantity_unit"),
        ({"net_quantity_unit": "kg"}, "net_quantity"),
    ],
)
def test_half_of_a_quantity_is_refused(fields, wrong):
    product = bottle(net_quantity=None, net_quantity_unit="")
    for name, value in fields.items():
        setattr(product, name, value)
    with pytest.raises(ValidationError) as refused:
        product.clean()
    assert set(refused.value.message_dict) == {wrong}

    written = ProductWriteSerializer(
        Product.objects.get(pk=product.pk), data=fields, partial=True
    )
    assert not written.is_valid()
    assert set(written.errors) == {wrong}
    assert written.errors[wrong][0].code == "net_quantity_incomplete"


def test_the_write_api_reads_what_it_is_not_given_from_the_product():
    written = ProductWriteSerializer(
        bottle(), data={"net_quantity": "500"}, partial=True
    )
    assert written.is_valid(), written.errors
    assert written.save().price_per_unit.amount == Decimal("15.00")


@pytest.mark.parametrize("quantity", ["0", "-1", "0.0004"])
def test_a_quantity_that_is_none_is_refused(quantity):
    written = ProductWriteSerializer(
        bottle(), data={"net_quantity": quantity}, partial=True
    )
    assert not written.is_valid()
    assert set(written.errors) == {"net_quantity"}


def test_the_messages_about_a_lower_price_name_both(
    django_capture_on_commit_callbacks,
):
    """An announced reduction says the price per unit before and after
    (decision 91354/2017, art. 78 par. 2)."""
    product = bottle()
    ProductFavourite.objects.create(
        user=UserAccountFactory(num_addresses=0), product=product
    )
    ProductAlert.objects.create(
        kind=ProductAlertKind.PRICE_DROP,
        product=product,
        email="guest@example.com",
        language_code="en",
        target_price=Money("100.00", "EUR"),
    )
    with django_capture_on_commit_callbacks(execute=True):
        reduced(product)

    note = Notification.objects.get()
    assert "from €7.50 (€10.00 per litre) to €6.00 (€8.00 per litre)." in (
        note.safe_translation_getter("message", language_code="en")
    )
    assert (
        "από 7,50\xa0€ (10,00\xa0€ ανά λίτρο) σε 6,00\xa0€ (8,00\xa0€ ανά λίτρο)."
        in note.safe_translation_getter("message", language_code="el")
    )
    [email] = mail.outbox
    [html] = [body for body, _type in multipart_email(email).alternatives]
    assert "New price: €6.00 (€8.00 per litre)\n" in email.body
    assert "reduction: €7.50 (€10.00 per litre)\n" in email.body
    # As large as the price itself.
    assert "€6.00<br>€8.00 per litre</span>" in html
    assert "</strong> €7.50 (€10.00 per litre)" in html
