"""``POST /api/v1/order/{id}/reorder`` (``OrderViewSet.reorder``,
``src/order/views/order/viewset.py``) and
``OrderReorder.reorder_to_cart`` (``src/order/lifecycle/reorder.py``).

A past order's lines are copied into the caller's own cart. Inactive and
out-of-stock products are reported in ``skipped_items``; a line with
less stock than was ordered is added at the stock level and reported in
BOTH lists with reason ``partial``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from typing import Protocol

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from order.enum.attribution import OrderSourceType
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.inventory.reservations import StockReservations
from order.models import OrderAttribution, StockReservation
from order.models.order import AMOUNT_MISMATCH_FLAG
from product.factories.product import ProductFactory
from product.models import Product
from tests.utils.guest_checkout import STOCK, GuestCheckout
from user.factories.account import UserAccountFactory
from user.models import UserAccount

pytestmark = pytest.mark.django_db


def _url(order) -> str:
    return reverse("order-reorder", kwargs={"pk": order.pk})


def _client(user=None) -> APIClient:
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client


def _order_with(user, *lines):
    """An order for *user* holding ``(product, quantity)`` lines."""
    order = OrderFactory(
        user=user,
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
    )
    for product, quantity in lines:
        order.items.create(
            product=product,
            price=Money(Decimal("10.00"), "EUR"),
            quantity=quantity,
        )
    return order


class TestReorderAccess:
    def test_anonymous_caller_is_401(self):
        order = _order_with(
            UserAccountFactory(), (ProductFactory(stock=5, active=True), 1)
        )

        response = _client().post(_url(order))

        assert response.status_code == 401
        assert not CartItem.objects.exists()

    def test_another_users_order_is_forbidden(self):
        order = _order_with(
            UserAccountFactory(), (ProductFactory(stock=5, active=True), 1)
        )
        intruder = UserAccountFactory()

        response = _client(intruder).post(_url(order))

        assert response.status_code == 403
        assert not Cart.objects.filter(user=intruder).exists()
        assert not CartItem.objects.exists()

    def test_a_guest_order_cannot_be_reordered_by_a_signed_in_user(self):
        order = _order_with(None, (ProductFactory(stock=5, active=True), 1))
        user = UserAccountFactory()

        response = _client(user).post(_url(order))

        assert response.status_code == 403
        assert not CartItem.objects.exists()


class TestReorderToCart:
    @pytest.mark.parametrize(
        "path", ["/api/v1/cart/item", "/api/v1/order/{id}/reorder"]
    )
    def test_the_refusal_of_a_full_cart_has_a_body_of_its_own(
        self, openapi_schema, path
    ):
        """So a client that is generated knows ``limit``."""
        declared = json.dumps(
            openapi_schema["paths"][path]["post"]["responses"]["400"]
        )

        assert "#/components/schemas/CartLineLimitError" in declared
        body = openapi_schema["components"]["schemas"]["CartLineLimitError"]
        assert body["properties"]["limit"]["type"] == "integer"
        assert set(body["required"]) == {"code", "detail", "limit"}

    def test_overflow_refuses_the_whole_reorder(self, settings):
        settings.CART_MAX_LINES = 2
        user = UserAccountFactory()
        cart = Cart.objects.create(user=user)
        own, first, extra = ProductFactory.create_batch(3, stock=5, active=True)
        CartItem.objects.create(cart=cart, product=own, quantity=1)
        order = _order_with(user, (first, 1), (extra, 1))

        response = _client(user).post(_url(order), HTTP_ACCEPT_LANGUAGE="el")

        assert response.status_code == 400
        assert response.json() == {
            "code": "cart_line_limit",
            "limit": 2,
            "detail": "Το καλάθι σας χωράει έως 2 διαφορετικά προϊόντα.",
        }
        assert list(cart.items.values_list("product_id", "quantity")) == [
            (own.id, 1)
        ]

    def test_every_line_in_stock_is_added_to_the_users_cart(self):
        user = UserAccountFactory()
        first = ProductFactory(stock=10, active=True)
        second = ProductFactory(stock=10, active=True)
        order = _order_with(user, (first, 2), (second, 3))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        cart = Cart.objects.get(user=user)
        assert response.data["cart_id"] == cart.id
        assert response.data["skipped_items"] == []
        assert sorted(
            (item["product_id"], item["added_quantity"])
            for item in response.data["added_items"]
        ) == sorted([(first.id, 2), (second.id, 3)])
        assert dict(cart.items.values_list("product_id", "quantity")) == {
            first.id: 2,
            second.id: 3,
        }

    def test_inactive_product_is_skipped(self):
        user = UserAccountFactory()
        inactive = ProductFactory(stock=10, active=False)
        order = _order_with(user, (inactive, 2))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        assert response.data["added_items"] == []
        assert response.data["skipped_items"] == [
            {
                "product_id": inactive.id,
                "requested_quantity": 2,
                "added_quantity": 0,
                "reason": "inactive",
            }
        ]
        assert not CartItem.objects.filter(product=inactive).exists()

    def test_out_of_stock_product_is_skipped(self):
        user = UserAccountFactory()
        sold_out = ProductFactory(stock=0, active=True)
        order = _order_with(user, (sold_out, 1))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        assert response.data["added_items"] == []
        assert response.data["skipped_items"] == [
            {
                "product_id": sold_out.id,
                "requested_quantity": 1,
                "added_quantity": 0,
                "reason": "out_of_stock",
            }
        ]
        assert not CartItem.objects.filter(product=sold_out).exists()

    def test_short_stock_adds_what_is_left_and_reports_it_as_partial(self):
        user = UserAccountFactory()
        scarce = ProductFactory(stock=2, active=True)
        order = _order_with(user, (scarce, 5))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        partial = {
            "product_id": scarce.id,
            "requested_quantity": 5,
            "added_quantity": 2,
            "reason": "partial",
        }
        assert response.data["added_items"] == [partial]
        assert response.data["skipped_items"] == [partial]
        assert CartItem.objects.get(product=scarce).quantity == 2

    def test_mixed_order_adds_available_lines_and_skips_the_rest(self):
        user = UserAccountFactory()
        available = ProductFactory(stock=10, active=True)
        inactive = ProductFactory(stock=10, active=False)
        order = _order_with(user, (available, 1), (inactive, 1))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        assert [i["product_id"] for i in response.data["added_items"]] == [
            available.id
        ]
        assert [i["product_id"] for i in response.data["skipped_items"]] == [
            inactive.id
        ]
        assert list(
            Cart.objects.get(user=user).items.values_list(
                "product_id", flat=True
            )
        ) == [available.id]

    def test_existing_cart_line_is_merged_not_duplicated(self):
        user = UserAccountFactory()
        product = ProductFactory(stock=10, active=True)
        cart = Cart.objects.create(user=user)
        CartItem.objects.create(cart=cart, product=product, quantity=1)
        order = _order_with(user, (product, 2))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        assert response.data["cart_id"] == cart.id
        line = CartItem.objects.get(cart=cart, product=product)
        assert line.quantity == 3
        assert CartItem.objects.filter(cart=cart).count() == 1

    def test_the_cart_is_locked_before_any_line_is_read(self):
        """Two reorders racing for one user must run one after the other:
        each reads "no line yet" otherwise, and the second insert breaks
        the cart's one-line-per-product constraint."""
        user = UserAccountFactory()
        order = _order_with(user, (ProductFactory(stock=5, active=True), 1))
        cart_table = Cart._meta.db_table
        line_table = CartItem._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        cart_id = response.data["cart_id"]
        sql = [query["sql"] for query in queries.captured_queries]
        cart_lock = next(
            (
                i
                for i, q in enumerate(sql)
                if f'FROM "{cart_table}"' in q
                and "FOR UPDATE" in q
                and f'"{cart_table}"."id" = {cart_id}' in q
            ),
            None,
        )
        assert cart_lock is not None, "\n".join(sql)
        first_line_read = next(
            i for i, q in enumerate(sql) if f'FROM "{line_table}"' in q
        )
        assert cart_lock < first_line_read

    def test_merged_line_is_capped_at_stock_and_reported_partial(self):
        user = UserAccountFactory()
        product = ProductFactory(stock=3, active=True)
        cart = Cart.objects.create(user=user)
        CartItem.objects.create(cart=cart, product=product, quantity=2)
        order = _order_with(user, (product, 3))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        partial = {
            "product_id": product.id,
            "requested_quantity": 3,
            "added_quantity": 1,
            "reason": "partial",
        }
        assert response.data["added_items"] == [partial]
        assert response.data["skipped_items"] == [partial]
        assert CartItem.objects.get(cart=cart, product=product).quantity == 3

    def test_line_already_holding_all_stock_adds_nothing(self):
        user = UserAccountFactory()
        product = ProductFactory(stock=3, active=True)
        cart = Cart.objects.create(user=user)
        CartItem.objects.create(cart=cart, product=product, quantity=3)
        order = _order_with(user, (product, 2))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        assert response.data["added_items"] == []
        assert response.data["skipped_items"] == [
            {
                "product_id": product.id,
                "requested_quantity": 2,
                "added_quantity": 0,
                "reason": "partial",
            }
        ]
        assert CartItem.objects.get(cart=cart, product=product).quantity == 3

    def test_reorder_never_touches_another_users_cart(self):
        user = UserAccountFactory()
        product = ProductFactory(stock=10, active=True)
        bystander_cart = Cart.objects.create(user=UserAccountFactory())
        order = _order_with(user, (product, 1))

        response = _client(user).post(_url(order))

        assert response.status_code == 200, response.data
        assert response.data["cart_id"] != bystander_cart.id
        assert not bystander_cart.items.exists()


OTHER_CART = "another-cart"


def _user_checkout() -> tuple[GuestCheckout, UserAccount]:
    """A signed-in shopper's checkout whose cart is ready for a reorder."""
    user = UserAccountFactory(num_addresses=0)
    checkout = GuestCheckout()
    checkout.cart.user = user
    checkout.cart.save(update_fields=["user"])
    return checkout, user


def _unpaid_order(
    checkout: GuestCheckout, user, quantity: int
) -> tuple[GuestCheckout, object]:
    CartItem.objects.filter(pk=checkout.item.pk).update(quantity=quantity)
    checkout.item.refresh_from_db()
    checkout.order(extra={"user": user})
    assert checkout.stock() == STOCK - quantity
    checkout.item.delete()
    return checkout, user


def _held_elsewhere(product: Product, quantity: int) -> None:
    StockReservations.reserve_stock(product.pk, quantity, session_id=OTHER_CART)


def _case_plain():
    checkout, user = _user_checkout()
    checkout.item.delete()
    return user, checkout.product, STOCK


def _case_own_order_took_all():
    checkout, user = _user_checkout()
    _unpaid_order(checkout, user, STOCK)
    return user, checkout.product, STOCK


def _case_own_order_took_part():
    checkout, user = _user_checkout()
    _unpaid_order(checkout, user, STOCK - 2)
    return user, checkout.product, STOCK


def _case_own_order_beside_enough_stock():
    checkout, user = _user_checkout()
    _unpaid_order(checkout, user, 3)
    return user, checkout.product, 5


def _case_own_hold():
    checkout, user = _user_checkout()
    CartItem.objects.filter(pk=checkout.item.pk).update(quantity=STOCK)
    checkout.item.refresh_from_db()
    checkout.reserve()
    checkout.item.delete()
    return user, checkout.product, STOCK


def _case_another_carts_hold():
    checkout, user = _user_checkout()
    checkout.item.delete()
    _held_elsewhere(checkout.product, 2)
    return user, checkout.product, STOCK


def _case_another_carts_hold_that_ended():
    user, product, requested = _case_another_carts_hold()
    StockReservation.objects.filter(session_id=OTHER_CART).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    return user, product, requested


def _case_own_order_and_another_carts_hold():
    user, product, requested = _case_own_order_took_part()
    _held_elsewhere(product, 2)
    return user, product, requested


def _case_another_carts_hold_of_more_than_there_is():
    checkout, user = _user_checkout()
    checkout.item.delete()
    _held_elsewhere(checkout.product, 4)
    Product.objects.filter(pk=checkout.product.pk).update(stock=2)
    return user, checkout.product, STOCK


def _case_own_order_and_a_hold_of_more_than_there_is():
    checkout, user = _user_checkout()
    _unpaid_order(checkout, user, STOCK - 4)
    _held_elsewhere(checkout.product, 4)
    Product.objects.filter(pk=checkout.product.pk).update(stock=2)
    return user, checkout.product, STOCK


def _case_another_carts_order():
    other = GuestCheckout()
    CartItem.objects.filter(pk=other.item.pk).update(quantity=STOCK)
    other.item.refresh_from_db()
    other.order()
    user = UserAccountFactory(num_addresses=0)
    return user, other.product, STOCK


def _case_own_order_the_checkout_leaves_alone():
    checkout, user = _user_checkout()
    _unpaid_order(checkout, user, STOCK)
    order = checkout.product.order_items.get().order
    order.metadata[AMOUNT_MISMATCH_FLAG] = {"received": "1.00"}
    order.save(update_fields=["metadata"])
    return user, checkout.product, STOCK


def _case_an_agents_order():
    checkout, user = _user_checkout()
    _unpaid_order(checkout, user, STOCK)
    OrderAttribution.objects.update(source_type=OrderSourceType.AGENT)
    return user, checkout.product, STOCK


def _case_switched_off():
    checkout, user = _user_checkout()
    checkout.item.delete()
    Product.objects.filter(pk=checkout.product.pk).update(active=False)
    return user, checkout.product, STOCK


def _case_deleted():
    checkout, user = _user_checkout()
    checkout.item.delete()
    checkout.product.delete()
    return user, checkout.product, STOCK


def _case_deleted_with_an_own_order():
    checkout, user = _user_checkout()
    _unpaid_order(checkout, user, STOCK)
    checkout.product.delete()
    return user, checkout.product, STOCK


class _ReorderCaseBuilder(Protocol):
    __name__: str

    def __call__(self) -> tuple[UserAccount, Product, int]: ...


#: Rows of #1483's table applied to "order again": builder, added quantity,
#: and reason (empty when every requested unit was added).
REORDER_CASES: list[tuple[_ReorderCaseBuilder, int, str]] = [
    (_case_plain, 10, ""),
    (_case_own_order_took_all, 10, ""),
    (_case_own_order_took_part, 10, ""),
    (_case_own_order_beside_enough_stock, 5, ""),
    (_case_own_hold, 10, ""),
    (_case_another_carts_hold, 8, "partial"),
    (_case_another_carts_hold_that_ended, 10, ""),
    (_case_own_order_and_another_carts_hold, 8, "partial"),
    (_case_another_carts_hold_of_more_than_there_is, 0, "out_of_stock"),
    (_case_own_order_and_a_hold_of_more_than_there_is, 4, "partial"),
    (_case_another_carts_order, 0, "out_of_stock"),
    (_case_own_order_the_checkout_leaves_alone, 0, "out_of_stock"),
    (_case_an_agents_order, 0, "out_of_stock"),
    (_case_switched_off, 0, "inactive"),
    (_case_deleted, 0, "inactive"),
    (_case_deleted_with_an_own_order, 0, "inactive"),
]


class TestReorderJudgesByTheCartsRule:
    """``OrderReorder.reorder_to_cart`` judges every product by the cart's own
    rule (``Product.is_purchasable`` and ``StockReservations.units_for_cart``),
    read once for the whole order (#1491)."""

    @pytest.mark.parametrize(
        ("build", "expected_added", "expected_reason"),
        [
            pytest.param(*case, id=case[0].__name__.removeprefix("_case_"))
            for case in REORDER_CASES
        ],
    )
    def test_reorder_judges_by_the_carts_rule(
        self, build, expected_added, expected_reason
    ):
        user, product, requested = build()
        past_order = _order_with(user, (product, requested))

        response = _client(user).post(_url(past_order))

        assert response.status_code == 200, response.data
        cart = Cart.objects.get(user=user)
        entry = {
            "product_id": product.id,
            "requested_quantity": requested,
            "added_quantity": expected_added,
            "reason": expected_reason,
        }
        if expected_reason == "":
            assert response.data["added_items"] == [entry]
            assert response.data["skipped_items"] == []
            assert (
                CartItem.objects.get(cart=cart, product=product).quantity
                == expected_added
            )
        elif expected_reason == "partial":
            assert response.data["added_items"] == [entry]
            assert response.data["skipped_items"] == [entry]
            assert (
                CartItem.objects.get(cart=cart, product=product).quantity
                == expected_added
            )
        else:
            assert response.data["added_items"] == []
            assert response.data["skipped_items"] == [entry]
            assert not CartItem.objects.filter(
                cart=cart, product=product
            ).exists()

    def test_existing_cart_line_counts_own_unpaid_order_units(self):
        """A line already in the cart asks ``units_for_cart`` for its merged
        total, so free stock covering only the reorder's delta does not hide
        the cart's own unpaid order's units."""
        checkout, user = _user_checkout()
        _unpaid_order(checkout, user, STOCK - 3)
        assert checkout.stock() == 3
        CartItem.objects.create(
            cart=checkout.cart, product=checkout.product, quantity=2
        )
        past_order = _order_with(user, (checkout.product, 3))

        response = _client(user).post(_url(past_order))

        assert response.status_code == 200, response.data
        assert response.data["added_items"] == [
            {
                "product_id": checkout.product.id,
                "requested_quantity": 3,
                "added_quantity": 3,
                "reason": "",
            }
        ]
        assert response.data["skipped_items"] == []
        assert (
            CartItem.objects.get(
                cart=checkout.cart, product=checkout.product
            ).quantity
            == 5
        )

    def test_the_units_are_read_once_for_the_whole_order(self):
        checkout, user = _user_checkout()
        _unpaid_order(checkout, user, STOCK)
        extras = ProductFactory.create_batch(
            5, num_images=0, num_reviews=0, stock=0, active=True
        )
        past_order = _order_with(
            user,
            (checkout.product, 2),
            *((product, 1) for product in extras),
        )

        with CaptureQueriesContext(connection) as captured:
            response = _client(user).post(_url(past_order))

        assert response.status_code == 200, response.data
        assert sum('"held_quantity"' in q["sql"] for q in captured) == 1
        assert sum('FROM "order_stocklog"' in q["sql"] for q in captured) == 1

    def test_the_unpaid_orders_are_not_read_when_free_stock_suffices(self):
        user, product, requested = _case_own_order_beside_enough_stock()
        past_order = _order_with(user, (product, requested))

        with CaptureQueriesContext(connection) as captured:
            response = _client(user).post(_url(past_order))

        assert response.status_code == 200, response.data
        assert response.data["added_items"][0]["added_quantity"] == requested
        assert sum('FROM "order_stocklog"' in q["sql"] for q in captured) == 0
