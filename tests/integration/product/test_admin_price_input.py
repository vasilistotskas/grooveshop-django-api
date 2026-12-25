"""Prices typed into the product's own page of the store admin."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from djmoney.money import Money

from core.utils.numbers import THOUSANDS_OR_DECIMALS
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
