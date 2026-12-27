"""API-level binding regressions — the gap the first review round
exposed: the service bound one cart instance while the views serialized
freshly reloaded ones, so GET /cart showed retail while checkout charged
the wholesale total.
These tests pin the WIRE behavior, not the service layer.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from knox.models import get_token_model
from rest_framework import status
from rest_framework.test import APIClient

from b2b.factories import BusinessProfileFactory, CustomerGroupFactory
from b2b.models import PriceListItem
from cart.factories import CartFactory, CartItemFactory
from cart.models import Cart
from country.models import Country
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from promotion.factories import PromotionCodeFactory, PromotionFactory
from promotion.models import CartPromotionCode
from tests.utils.shipping import enable_rate
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db


def _wholesale_buyer(discount="10.00", **group_kwargs):
    group = CustomerGroupFactory(
        discount_percent=Decimal(discount), **group_kwargs
    )
    profile = BusinessProfileFactory(approved=True, customer_group=group)
    return profile.user, group


def _cart_with_line(user, price="100.00", quantity=1):
    cart = CartFactory(user=user)
    cart.items.all().delete()
    product = ProductFactory(
        price=Money(Decimal(price), "EUR"),
        discount_percent=Decimal(0),
        vat=VatFactory(value=0),
        stock=10,
        active=True,
    )
    CartItemFactory(cart=cart, product=product, quantity=quantity)
    return cart, product


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


class TestCartReadBinding:
    def test_get_cart_returns_wholesale_prices_and_badge(
        self, b2b_tenant, enable_wholesale
    ):
        user, group = _wholesale_buyer(discount="10.00")
        _cart_with_line(user, "100.00", quantity=2)

        response = _client(user).get(reverse("cart-detail"))

        assert response.status_code == status.HTTP_200_OK
        data = response.data
        # Pre-render response.data: Decimals, snake_case.
        assert data["total_price"] == Decimal("180.00")  # 2 × 90 net
        assert data["b2b_pricing"]["applied"] is True
        assert data["b2b_pricing"]["group_name"] == group.name
        assert data["b2b_pricing"]["allow_promotions"] is False
        assert data["b2b_pricing"]["below_minimum"] is False
        line = data["items"][0]
        assert line["final_price"] == Decimal("90.00")

    def test_a_whole_list_adds_each_product_at_the_groups_price(
        self, b2b_tenant, enable_wholesale
    ):
        user, _group = _wholesale_buyer(discount="10.00")
        cart, _held = _cart_with_line(user, "50.00")
        product = ProductFactory(
            price=Money(Decimal("100.00"), "EUR"),
            discount_percent=Decimal(0),
            vat=VatFactory(value=0),
            stock=10,
            active=True,
        )

        response = _client(user).put(
            reverse("cart-item-list"),
            {"items": [{"product": product.pk, "quantity": 2}]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.data["total_price"] == Decimal("180.00")
        [line] = cart.items.all()
        assert line.price_at_add == Money("90.00", "EUR")

    def test_a_whole_list_reads_the_groups_prices_once(
        self, b2b_tenant, enable_wholesale
    ):
        def price_reads(count: int) -> int:
            user, _group = _wholesale_buyer()
            products = ProductFactory.create_batch(count, stock=10, active=True)
            with CaptureQueriesContext(connection) as captured:
                response = _client(user).put(
                    reverse("cart-item-list"),
                    {
                        "items": [
                            {"product": product.pk, "quantity": 1}
                            for product in products
                        ]
                    },
                    format="json",
                )
            assert response.status_code == status.HTTP_200_OK, response.json()
            table = f'FROM "{PriceListItem._meta.db_table}"'
            return sum(table in query["sql"] for query in captured)

        assert price_reads(5) == price_reads(1)

    def test_get_cart_stays_retail_for_pending_profile(
        self, b2b_tenant, enable_wholesale
    ):
        profile = BusinessProfileFactory(
            customer_group=CustomerGroupFactory(discount_percent=Decimal(10))
        )  # PENDING
        _cart_with_line(profile.user, "100.00")

        response = _client(profile.user).get(reverse("cart-detail"))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["total_price"] == Decimal("100.00")
        assert response.data["b2b_pricing"] is None

    def test_below_minimum_flag(self, b2b_tenant, enable_wholesale):
        user, _group = _wholesale_buyer(
            discount="10.00", min_order_value=Money("500.00", "EUR")
        )
        _cart_with_line(user, "100.00")

        response = _client(user).get(reverse("cart-detail"))

        assert response.data["b2b_pricing"]["below_minimum"] is True
        assert response.data["b2b_pricing"]["min_order_value"] == "500.00"

    def test_get_cart_item_endpoint_returns_wholesale_line(
        self, b2b_tenant, enable_wholesale
    ):
        """The item endpoints materialize carts via select_related —
        they must price bound lines wholesale too."""
        user, _group = _wholesale_buyer(discount="10.00")
        cart, _product = _cart_with_line(user, "100.00")
        item = cart.items.first()

        response = _client(user).get(
            reverse("cart-item-detail", args=[item.pk])
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["final_price"] == Decimal("90.00")


class TestCouponGateOnWire:
    def test_apply_coupon_refused_on_wholesale_cart(
        self, b2b_tenant, enable_wholesale
    ):
        user, _group = _wholesale_buyer()
        _cart_with_line(user, "100.00")
        # The coupon endpoint is plan-gated on promotions too.
        b2b_tenant.promotions_enabled = True
        b2b_tenant.save(update_fields=["promotions_enabled"])
        code = PromotionCodeFactory(
            promotion=PromotionFactory(benefit_value=Decimal(10))
        )

        def _get(key, default=None):
            return {
                "B2B_WHOLESALE_ENABLED": True,
                "PROMOTIONS_ENABLED": True,
            }.get(key, default)

        with (
            patch("extra_settings.models.Setting.get", side_effect=_get),
            patch("extra_settings.models.Setting.get", side_effect=_get),
        ):
            response = _client(user).post(
                reverse("cart-coupon"), {"code": code.code}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["reason"] == "discount_code_combination_disallowed"
        assert response.data["detail"] == (
            "Το καλάθι έχει ήδη ίση ή καλύτερη προσφορά, ή τιμές χονδρικής "
            "στις οποίες δεν ισχύουν κωδικοί"
        )
        # The dead code must not stay attached.
        assert not CartPromotionCode.objects.filter(cart__user=user).exists()

    def test_a_merge_judges_the_codes_at_the_wholesale_prices(
        self, b2b_tenant, enable_wholesale
    ):
        """No code applies to a wholesale cart, and none blocks its order:
        the one it has stays, though it is over."""
        user, _group = _wholesale_buyer()
        cart, _product = _cart_with_line(user, "100.00")
        guest, _product = _cart_with_line(None, "50.00")
        b2b_tenant.promotions_enabled = True
        b2b_tenant.save(update_fields=["promotions_enabled"])
        over = PromotionCodeFactory(
            promotion=PromotionFactory(
                ends_at=timezone.now() - timedelta(days=1)
            )
        )
        CartPromotionCode.objects.create(cart=cart, code=over)
        CartPromotionCode.objects.create(
            cart=guest, code=PromotionCodeFactory()
        )

        def _get(key, default=None):
            return {
                "B2B_WHOLESALE_ENABLED": True,
                "PROMOTIONS_ENABLED": True,
            }.get(key, default)

        with patch("extra_settings.models.Setting.get", side_effect=_get):
            response = _client(user).get(
                reverse("cart-detail"), headers={"X-Cart-Id": str(guest.uuid)}
            )

        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["items"]) == 2
        assert [row.code for row in cart.applied_codes.all()] == [over]

    def test_no_code_joins_a_wholesale_cart_left_without_products(
        self, b2b_tenant, enable_wholesale
    ):
        user, _group = _wholesale_buyer()
        cart, guest = Cart.objects.create(user=user), Cart.objects.create()
        b2b_tenant.promotions_enabled = True
        b2b_tenant.save(update_fields=["promotions_enabled"])
        CartPromotionCode.objects.create(
            cart=guest, code=PromotionCodeFactory()
        )

        def _get(key, default=None):
            return {
                "B2B_WHOLESALE_ENABLED": True,
                "PROMOTIONS_ENABLED": True,
            }.get(key, default)

        with patch("extra_settings.models.Setting.get", side_effect=_get):
            response = _client(user).get(
                reverse("cart-detail"), headers={"X-Cart-Id": str(guest.uuid)}
            )

        assert response.status_code == status.HTTP_200_OK
        assert not Cart.objects.filter(pk=guest.pk).exists()
        assert not cart.applied_codes.exists()


class TestQuoteBinding:
    def test_the_quote_prices_the_wholesale_total(
        self, b2b_tenant, enable_wholesale
    ):
        """What the order is created at, and so what the shopper pays
        afterwards: never the retail base."""

        # A ShippingRate is per-country now — make sure GR's is active
        # with a threshold the 90.00 wholesale total (but not
        # necessarily a retail total) clears, regardless of which
        # schema this test's tenant binding leaves active.
        enable_rate(
            Country.objects.get(alpha_2="GR"),
            free_shipping_threshold=Decimal("50.00"),
        )

        user, _group = _wholesale_buyer(discount="10.00")
        _cart_with_line(user, "100.00")
        pay_way = PayWayFactory(
            settlement=PaySettlement.ONLINE,
            provider_code="stripe",
            cost=Money(Decimal(0), "EUR"),
            free_threshold=Money(Decimal(0), "EUR"),
        )

        def _get(key, default=None):
            return {"B2B_WHOLESALE_ENABLED": True}.get(key, default)

        with (
            # The store holds the provider's credentials: a pay way it
            # could not charge with is not offered.
            patch(
                "pay_way.services.PayWayService.is_provider_configured",
                return_value=True,
            ),
            patch("extra_settings.models.Setting.get", side_effect=_get),
        ):
            response = _client(user).post(
                reverse("cart-quote"),
                {
                    "pay_way_id": pay_way.id,
                    "shipping_kind": "home_delivery",
                    "country_id": "GR",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        # Wholesale items total, free shipping, no fee — NEVER the
        # 100.00 retail base the pre-fix views priced.
        assert response.data["amount_due"] == Decimal("90.00")


class TestCartTokenBindsToOwner:
    """The assistant calls anonymously: pricing must follow the cart's
    owner, not ``request.user``."""

    def _gateway_for(self, user):
        _auth, raw = get_token_model().objects.create(user)
        login = APIClient()
        login.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        token = login.post(reverse("cart-agent-token")).data["token"]
        gateway = APIClient()
        gateway.credentials(HTTP_X_CART_TOKEN=token)
        return gateway

    def test_cart_read_prices_wholesale(self, b2b_tenant, enable_wholesale):
        user, group = _wholesale_buyer(discount="10.00")
        _cart_with_line(user, "100.00", quantity=2)

        response = self._gateway_for(user).get(reverse("cart-detail"))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["total_price"] == Decimal("180.00")
        assert response.data["b2b_pricing"]["group_name"] == group.name
        assert response.data["items"][0]["final_price"] == Decimal("90.00")

    def test_item_endpoints_price_wholesale(self, b2b_tenant, enable_wholesale):
        user, _group = _wholesale_buyer(discount="10.00")
        cart, _product = _cart_with_line(user, "100.00")
        item = cart.items.first()
        gateway = self._gateway_for(user)

        read = gateway.get(reverse("cart-item-detail", args=[item.pk]))
        listed = gateway.get(reverse("cart-item-list"))

        assert read.data["final_price"] == Decimal("90.00")
        assert listed.data["results"][0]["final_price"] == Decimal("90.00")

    def test_a_retail_owner_stays_retail(self, b2b_tenant, enable_wholesale):
        profile = BusinessProfileFactory(
            customer_group=CustomerGroupFactory(discount_percent=Decimal(10))
        )  # PENDING
        _cart_with_line(profile.user, "100.00")

        response = self._gateway_for(profile.user).get(reverse("cart-detail"))

        assert response.data["total_price"] == Decimal("100.00")
        assert response.data["b2b_pricing"] is None
