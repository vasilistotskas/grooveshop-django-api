"""Numbers typed into the real pages of the store admin: a product's price,
weight and stock, a store setting, and the price filter of the list."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from djmoney.money import Money
from extra_settings.models import Setting
from measurement.measures import Weight

from core.utils.numbers import THOUSANDS_OR_DECIMALS, may_be_thousands
from product.factories.product import ProductFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import submit_change_page
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


@pytest.fixture
def product():
    return ProductFactory(
        price=Money(Decimal("9.90"), "EUR"),
        discount_percent=Decimal(0),
        stock=5,
        num_images=0,
        num_reviews=0,
    )


def _save(client, product, **changes):
    url = reverse("admin:product_product_change", args=[product.pk])
    response = submit_change_page(client, url, **changes)
    product.refresh_from_db()
    return response


@pytest.mark.parametrize(
    ("typed", "price"),
    [("24,90", "24.90"), ("24.90", "24.90"), ("1.234,50", "1234.50")],
)
def test_a_price_takes_a_comma_and_a_point(client, product, typed, price):
    response = _save(client, product, price_0=typed, discount_percent="12,5")

    assert response.status_code == 302
    assert product.price == Money(Decimal(price), "EUR")
    assert product.discount_percent == Decimal("12.50")


def test_a_price_that_is_two_numbers_changes_nothing(client, product):
    response = _save(client, product, price_0="1.234")

    assert response.status_code == 200
    form = response.context["adminform"].form
    assert form.errors == {"price": [str(THOUSANDS_OR_DECIMALS)]}
    assert product.price == Money(Decimal("9.90"), "EUR")


@pytest.mark.parametrize(
    ("field", "typed"),
    [
        ("weight_0", "1.500"),
        ("weight_0", "1,500"),
        ("stock", "1.000"),
        ("points_coefficient", "1.500"),
        ("net_quantity", "1.500"),
    ],
)
def test_a_number_that_is_two_numbers_is_asked_about(
    client, product, field, typed
):
    response = _save(client, product, **{field: typed})

    assert response.status_code == 200
    assert list(response.context["adminform"].form.errors) == [
        field.removesuffix("_0")
    ]


def test_an_unclear_weight_the_page_showed_is_kept(client, product):
    product.weight = Weight(g=1.234)
    product.save()

    page = client.get(
        reverse("admin:product_product_change", args=[product.pk])
    )
    form = page.context["adminform"].form
    shown = form.fields["weight"].widget.decompress(form["weight"].initial)
    assert may_be_thousands(str(shown[0])), shown

    assert _save(client, product).status_code == 302
    assert product.weight == Weight(g=1.234)


def test_a_net_quantity_the_page_showed_is_kept(client, product):
    """The box says 750, not 750.000, and 1.488 is not asked about."""
    for quantity, shown in (("750", "750"), ("1.488", "1.488")):
        product.net_quantity, product.net_quantity_unit = (
            Decimal(quantity),
            "m2",
        )
        product.save()

        page = client.get(
            reverse("admin:product_product_change", args=[product.pk])
        ).content.decode()
        [box] = [
            tag
            for tag in page.split("<input")[1:]
            if 'name="net_quantity"' in tag.split(">")[0]
        ]
        assert f'value="{shown}"' in box.split(">")[0]

        assert _save(client, product).status_code == 302
        assert product.net_quantity == Decimal(quantity)


@pytest.fixture
def setting():
    setting, _created = Setting.objects.update_or_create(
        name="GIFT_CARD_MAX_AMOUNT",
        defaults={"value_type": "decimal", "value_decimal": Decimal(500)},
    )
    return setting


@pytest.mark.parametrize(
    ("typed", "status", "stored"),
    [
        ("1.000", 200, "500"),
        ("1,000", 200, "500"),
        ("1000", 302, "1000"),
        ("1.000,50", 302, "1000.50"),
        (None, 302, "500"),
    ],
)
def test_the_money_of_a_store_setting(client, setting, typed, status, stored):
    """One column with ten decimals holds every decimal setting."""
    # A file box posts nothing unless a file is chosen.
    changes = {"value_file": "", "value_image": ""}
    if typed is not None:
        changes["value_decimal"] = typed

    response = submit_change_page(
        client,
        reverse("admin:extra_settings_setting_change", args=[setting.pk]),
        **changes,
    )

    assert response.status_code == status
    setting.refresh_from_db()
    assert setting.value_decimal == Decimal(stored)


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ({"price_from": "9,90"}, True),
        ({"price_from": "9.90", "price_to": "9,90"}, True),
        ({"price_from": "9,91"}, False),
        ({"stock_from": "1"}, True),
        ({"stock_from": "1,5"}, False),
        ({"stock_from": "1.5"}, False),
        ({"stock_from": "1.000"}, False),
        ({"price_from": "1.000"}, False),
        ({"discount_percent_to": "0,5"}, True),
    ],
)
def test_a_list_is_filtered_by_what_was_typed(client, product, query, found):
    page = client.get(reverse("admin:product_product_changelist"), query)

    assert page.status_code == 200
    assert (product in page.context["cl"].queryset) is found


def test_a_bound_nobody_can_read_shows_no_row_and_says_why(client, product):
    page = client.get(
        reverse("admin:product_product_changelist"), {"price_from": "1.000"}
    )

    assert list(page.context["cl"].queryset) == []
    [message] = [str(m) for m in page.context["messages"]]
    assert "1000" in message


def test_a_decimal_in_the_stock_filter_shows_no_row_and_says_why(
    client, product
):
    page = client.get(
        reverse("admin:product_product_changelist"), {"stock_from": "1,5"}
    )

    assert list(page.context["cl"].queryset) == []
    [message] = [str(m) for m in page.context["messages"]]
    assert message == "Απόθεμα: Εισάγετε έναν ακέραιο αριθμό."
