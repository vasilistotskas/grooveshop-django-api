"""``PUT /cart/item`` makes a list the whole list of a cart, or changes
nothing (django #1464).

A caller that sends the list it wants (what the agent gateway gets from UCP
and ACP) once wrote it line by line: a refusal or the rate limit in the middle
left the cart half changed.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.conf import settings as django_settings
from django.db import connection
from django.db.models.signals import post_save, pre_save
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from knox.models import get_token_model
from rest_framework import status
from rest_framework.test import APIClient
lazy from rest_framework.response import _MonkeyPatchedResponse

from cart.agent_token import mint_cart_token
from cart.lines import CartLines, WantedLine
from cart.models import Cart, CartAttribution, CartItem, CheckoutVisit
from cart.services import CartAttributionService, CartService
from cart.throttles import CartMutationAnonThrottle, CartMutationThrottle
from order.checkout.attribution import ClassifiedAttribution
from order.enum.attribution import OrderSourceType
from order.inventory.reservations import StockReservations
from order.models import StockReservation
from product.factories import ProductFactory
from product.models.product import Product
from promotion.factories import PromotionCodeFactory
from promotion.models import CartPromotionCode
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.concurrency import Worker, in_thread
from tests.utils.guest_checkout import STOCK, GuestCheckout
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

URL = "/api/v1/cart/item"


def _product(stock: int = 50, **fields) -> Product:
    return ProductFactory(
        price=Decimal("10.00"),
        stock=stock,
        active=fields.pop("active", True),
        discount_percent=0,
        num_images=0,
        num_reviews=0,
        **fields,
    )


def _products(count: int) -> list[Product]:
    return [_product() for _ in range(count)]


def _cart(*lines: tuple[Product, int], user=None) -> Cart:
    cart = Cart.objects.create(user=user)
    for product, quantity in lines:
        CartItem.objects.create(cart=cart, product=product, quantity=quantity)
    return cart


def _line(product: Product | int, quantity: int = 1) -> dict:
    pk = product if isinstance(product, int) else product.pk
    return {"product": pk, "quantity": quantity}


def _set(client: APIClient, *lines: dict, **body) -> _MonkeyPatchedResponse:
    return client.put(URL, {"items": list(lines), **body}, format="json")


def _guest(cart: Cart | None = None) -> APIClient:
    headers = {"Accept-Language": "en"}
    if cart is not None:
        headers["X-Cart-Id"] = str(cart.uuid)
    return APIClient(headers=headers)


def _signed_in(user) -> APIClient:
    client = APIClient(headers={"Accept-Language": "en"})
    client.force_authenticate(user)
    return client


def _agent(cart: Cart, **headers) -> APIClient:
    login, _raw = get_token_model().objects.create(cart.user)
    return APIClient(
        headers={
            "Accept-Language": "en",
            "X-Cart-Token": mint_cart_token(cart, login),
            **headers,
        }
    )


def _units(cart: Cart) -> dict[int, int]:
    return dict(
        CartItem.objects.filter(cart=cart).values_list("product_id", "quantity")
    )


def _rows(cart: Cart, *products: Product) -> list[dict]:
    """The rows of the cart's lines, every column, those of *products*."""
    lines = CartItem.objects.filter(cart=cart)
    if products:
        lines = lines.filter(product__in=products)
    return list(lines.order_by("pk").values())


@pytest.fixture
def full_cart() -> tuple[Cart, list[Product]]:
    """A guest's cart that holds as many products as a cart may, each added
    at a price of its own and from a suggestion of its own."""
    products = _products(django_settings.CART_MAX_LINES)
    cart = _cart(*((product, 2) for product in products))
    for place, line in enumerate(cart.items.order_by("pk")):
        CartItem.objects.filter(pk=line.pk).update(
            price_at_add=Money(place + 1, "EUR"),
            recommendation_impression_id=uuid.uuid4(),
        )
    return cart, products


class TestTheWholeList:
    def test_sixty_products_of_a_full_cart_give_way_to_sixty_others(
        self, full_cart
    ):
        cart, held = full_cart
        kept, new = held[60:], _products(60)
        stays = _rows(cart, *kept)

        response = _set(
            _guest(cart),
            *(_line(product, 2) for product in kept),
            *(_line(product, 3) for product in new),
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _units(cart) == {
            **{product.pk: 2 for product in kept},
            **{product.pk: 3 for product in new},
        }
        # Their id, price, suggestion and times: not one column was written.
        assert _rows(cart, *kept) == stays

    def test_it_answers_the_cart_as_a_read_does(self):
        first, second = _products(2)
        cart = _cart((first, 1))
        client = _guest(cart)

        response = _set(client, _line(second, 4))

        assert response.status_code == status.HTTP_200_OK
        read = client.get(reverse("cart-detail")).json()
        answered = response.json()
        # Each request of the cart's notes that it was used.
        for body in (read, answered):
            del body["lastActivity"]
        assert answered == read
        assert [
            (line["product"]["id"], line["quantity"])
            for line in answered["items"]
        ] == [(second.pk, 4)]

    def test_a_line_that_stays_gets_the_lists_quantity_and_keeps_the_rest(self):
        product = _product()
        cart = _cart((product, 2))
        impression = uuid.uuid4()
        cart.items.update(
            price_at_add=Money("3.33", "EUR"),
            recommendation_impression_id=impression,
        )
        [before] = _rows(cart)

        response = _set(_guest(cart), _line(product, 5))

        assert response.status_code == status.HTTP_200_OK
        [after] = _rows(cart)
        assert after.pop("updated_at") > before.pop("updated_at")
        assert after == {**before, "quantity": 5}

    def test_a_new_line_is_as_an_add_writes_it(self):
        product = _product()
        added, listed = _cart(), _cart()
        _guest(added).post(URL, _line(product, 3), format="json")

        response = _set(_guest(listed), _line(product, 3))

        assert response.status_code == status.HTTP_200_OK
        own = {"id", "uuid", "cart_id", "created_at", "updated_at"}
        [by_add], [by_list] = _rows(added), _rows(listed)
        assert {k: v for k, v in by_list.items() if k not in own} == {
            k: v for k, v in by_add.items() if k not in own
        }
        assert by_list["price_at_add"] == product.final_price.amount

    def test_an_empty_list_empties_the_cart_and_keeps_it(self):
        cart = _cart((_product(), 1), (_product(), 2))

        response = _set(_guest(cart))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["uuid"] == str(cart.uuid)
        assert response.json()["items"] == []
        assert _units(cart) == {}

    def test_a_list_is_never_missing_by_mistake(self):
        cart = _cart((_product(), 1))
        before = _rows(cart)

        response = _guest(cart).put(URL, {}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["fields"]["items"][0]["code"] == "required"
        assert _rows(cart) == before

    def test_what_the_cart_holds_beside_its_lines_stays(self):
        """Its coupon, its reminder and its stock holds: a hold is replaced
        when the checkout reserves again, as after any other change."""
        product, other = _products(2)
        cart = _cart((product, 1))
        CartPromotionCode.objects.create(cart=cart, code=PromotionCodeFactory())
        CheckoutVisit.objects.create(cart=cart, checkout_at=timezone.now())
        StockReservations.reserve_stock(
            product.pk, 1, session_id=str(cart.uuid)
        )
        kept = [
            list(model.objects.order_by("pk").values())
            for model in (CartPromotionCode, CheckoutVisit, StockReservation)
        ]

        response = _set(_guest(cart), _line(other))

        assert response.status_code == status.HTTP_200_OK
        assert [
            list(model.objects.order_by("pk").values())
            for model in (CartPromotionCode, CheckoutVisit, StockReservation)
        ] == kept

    @pytest.mark.parametrize("held", [0, 1])
    def test_it_asks_the_database_as_often_for_many_lines_as_for_few(
        self, held
    ):
        """New lines are one insert, and raised ones are one update."""

        def queries(count: int) -> int:
            products = _products(count)
            cart = _cart(*((product, held) for product in products if held))
            for product in products[::2]:
                StockReservations.reserve_stock(
                    product.pk, 1, session_id="another"
                )
            touch = ClassifiedAttribution(source_type=OrderSourceType.DIRECT)
            with CaptureQueriesContext(connection) as captured:
                CartLines(cart).replace(
                    [WantedLine(product.pk, held + 1) for product in products],
                    touch=touch,
                )
            assert set(_units(cart).values()) == {held + 1}
            return len(captured)

        assert queries(12) == queries(2)

    def test_a_changed_line_says_when(self):
        """``updated_at`` is set by hand: a bulk write sets none."""
        changed, kept = _products(2)
        cart = _cart((changed, 1), (kept, 1))
        long_ago = timezone.now() - timedelta(days=3)
        cart.items.update(updated_at=long_ago)

        _set(_guest(cart), _line(changed, 2), _line(kept, 1))

        assert cart.items.get(product=kept).updated_at == long_ago
        assert cart.items.get(product=changed).updated_at > long_ago


class TestOneRefusalRefusesTheList:
    @pytest.fixture
    def cart(self) -> Cart:
        """Two lines, each with a price and a suggestion of its own, and a
        source."""
        cart = _cart((_product(), 2), (_product(), 1))
        cart.items.update(
            price_at_add=Money("3.33", "EUR"),
            recommendation_impression_id=uuid.uuid4(),
        )
        CartAttribution.objects.create(
            cart=cart, source_type=OrderSourceType.SOCIAL, source="instagram"
        )
        return cart

    def _refused(self, cart: Cart, *lines: dict) -> dict:
        """Send a list of a good new line and *lines*, without the cart's
        own: accepted, it would change every line. Returns the refused lines."""
        before = (_rows(cart), CartAttribution.objects.values().get())

        response = _set(_guest(cart), _line(_product(), 1), *lines)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert before == (_rows(cart), CartAttribution.objects.values().get())
        body = response.json()
        assert set(body) == {"items", "code", "fields"}
        return body["fields"]["items"]

    def test_a_product_that_is_not_sold(self, cart):
        product = _product(active=False)

        refused = self._refused(cart, _line(product))

        name = product.safe_translation_getter("name", any_language=True)
        assert refused == {
            "1": {
                "product": [
                    {
                        "message": f"Product '{name}' is not available.",
                        "code": "product_unavailable",
                    }
                ]
            }
        }

    def test_a_product_beyond_its_stock(self, cart):
        product = _product(stock=3)

        refused = self._refused(cart, _line(product, 4))

        name = product.safe_translation_getter("name", any_language=True)
        assert refused == {
            "1": {
                "quantity": [
                    {
                        "message": f"Not enough stock for '{name}'. "
                        "Available: 3, Requested: 4",
                        "code": "insufficient_stock",
                    }
                ]
            }
        }

    def test_a_product_that_does_not_exist(self, cart):
        refused = self._refused(cart, _line(2**62))

        assert refused == {
            "1": {
                "product": [
                    {
                        "message": f'Invalid pk "{2**62}" - object does not '
                        "exist.",
                        "code": "does_not_exist",
                    }
                ]
            }
        }

    def test_a_product_named_twice_is_not_added_up(self, cart):
        product = _product()

        refused = self._refused(cart, _line(product, 1), _line(product, 2))

        assert refused == {
            "2": {
                "product": [
                    {
                        "message": "The product is in the list more than once.",
                        "code": "duplicate_product",
                    }
                ]
            }
        }

    @pytest.mark.parametrize(
        ("quantity", "code"),
        [
            (0, "quantity_not_positive"),
            (-1, "quantity_not_positive"),
            (1000, "quantity_too_large"),
        ],
    )
    def test_a_quantity_no_line_may_have(self, cart, quantity, code):
        refused = self._refused(cart, _line(_product(stock=5000), quantity))

        [[why]] = [line["quantity"] for line in refused.values()]
        assert (list(refused), why["code"]) == (["1"], code)

    def test_every_refused_line_is_named_at_once(self, cart):
        listed = _product()

        refused = self._refused(
            cart,
            _line(listed),
            _line(_product(active=False)),
            _line(_product(stock=1), 2),
            _line(2**62),
            _line(_product(), 0),
            _line(_product(), 7),
            _line(listed),
            _line(_product(stock=2), 9),
        )

        assert {
            place: {field: why["code"] for field, [why] in line.items()}
            for place, line in refused.items()
        } == {
            "2": {"product": "product_unavailable"},
            "3": {"quantity": "insufficient_stock"},
            "4": {"product": "does_not_exist"},
            "5": {"quantity": "quantity_not_positive"},
            "7": {"product": "duplicate_product"},
            "8": {"quantity": "insufficient_stock"},
        }

    def test_the_code_is_the_refusals_own_when_they_share_it(self, cart):
        client = _guest(cart)
        off = _line(_product(active=False))

        alone = _set(client, off).json()
        mixed = _set(client, off, _line(_product(stock=0))).json()

        assert alone["code"] == "product_unavailable"
        assert mixed["code"] == "invalid"

    def test_no_cart_is_left_behind_for_a_visitor_who_had_none(self):
        response = _set(_guest(), _line(_product(active=False)))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Cart.objects.exists()


class TestHowLongAListMayBe:
    def test_one_more_than_a_cart_holds_is_refused_before_it_is_read(
        self, settings
    ):
        settings.CART_MAX_LINES = 2
        cart = _cart((_product(), 1))
        before = _rows(cart)

        # Not one of them is a line.
        response = _guest(cart).put(URL, {"items": [None] * 3}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "detail": "Your cart can hold up to 2 different products.",
            "code": "cart_line_limit",
            "limit": 2,
        }
        assert _rows(cart) == before

    def test_as_many_as_a_cart_holds_take_the_place_of_as_many(self, settings):
        settings.CART_MAX_LINES = 2
        cart = _cart(*((product, 1) for product in _products(2)))
        new = _products(2)

        response = _set(_guest(cart), *(_line(product) for product in new))

        assert response.status_code == status.HTTP_200_OK
        assert _units(cart) == {product.pk: 1 for product in new}


class TestALineTheCartHoldsAlready:
    """It asks for what a change of its quantity would."""

    @pytest.mark.parametrize("quantity", [2, 3])
    def test_kept_or_lowered_it_is_not_judged(self, quantity):
        """The rest was sold, and the product switched off, since."""
        product, other = _product(), _product()
        cart = _cart((product, 3))
        Product.objects.filter(pk=product.pk).update(stock=0, active=False)

        response = _set(_guest(cart), _line(product, quantity), _line(other))

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _units(cart) == {product.pk: quantity, other.pk: 1}

    @pytest.mark.parametrize("quantity", [1998, 1500])
    def test_nor_for_having_more_than_one_write_may_ask(self, quantity):
        """Two adds of the most one may ask for make such a line."""
        product, other = _product(stock=5000), _product()
        cart = _cart((product, 1998))

        response = _set(_guest(cart), _line(product, quantity), _line(other))

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _units(cart) == {product.pk: quantity, other.pk: 1}

    def test_raised_above_what_one_write_may_ask_it_is_refused(self):
        product = _product(stock=5000)
        cart = _cart((product, 1998))

        response = _set(_guest(cart), _line(product, 1999))

        assert response.json()["code"] == "quantity_too_large"
        assert _units(cart) == {product.pk: 1998}

    def test_raised_it_is_refused_when_the_product_is_not_sold(self):
        product = _product()
        cart = _cart((product, 1))
        Product.objects.filter(pk=product.pk).update(active=False)

        response = _set(_guest(cart), _line(product, 2))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        [why] = response.json()["fields"]["items"]["0"]["product"]
        assert why["code"] == "product_unavailable"
        assert _units(cart) == {product.pk: 1}

    def test_raised_it_is_judged_by_its_whole_quantity(self):
        product = _product(stock=4)
        cart = _cart((product, 3))
        client = _guest(cart)

        refused = _set(client, _line(product, 5))
        raised = _set(client, _line(product, 4))

        assert refused.json()["code"] == "insufficient_stock"
        assert raised.status_code == status.HTTP_200_OK
        assert _units(cart) == {product.pk: 4}

    def test_what_the_carts_own_unpaid_order_took_is_the_carts(self):
        checkout = GuestCheckout()
        CartItem.objects.filter(pk=checkout.item.pk).update(quantity=STOCK - 2)
        checkout.order()
        client = _guest(checkout.item.cart)

        raised = _set(client, _line(checkout.product, STOCK))
        refused = _set(client, _line(checkout.product, STOCK + 1))

        assert raised.status_code == status.HTTP_200_OK, raised.json()
        assert refused.json()["code"] == "insufficient_stock"


class TestWhoseCart:
    def test_a_guest_who_names_a_cart(self):
        product = _product()
        cart = _cart((_product(), 1))

        response = _set(_guest(cart), _line(product, 2))

        assert response.json()["uuid"] == str(cart.uuid)
        assert _units(cart) == {product.pk: 2}

    def test_a_guest_who_names_a_cart_that_is_not_there(self):
        client = APIClient(
            headers={"Accept-Language": "en", "X-Cart-Id": str(uuid.uuid4())}
        )

        response = _set(client, _line(_product(), 2))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "cart_not_found"
        assert not Cart.objects.exists()
        assert not CartItem.objects.exists()

    def test_a_visitor_without_one_gets_one(self):
        product = _product()

        response = _set(_guest(), _line(product, 2))

        assert response.status_code == status.HTTP_200_OK
        cart = Cart.objects.get()
        assert response.json()["uuid"] == str(cart.uuid)
        assert (cart.user_id, _units(cart)) == (None, {product.pk: 2})

    @pytest.mark.parametrize("has_a_cart", [True, False])
    def test_a_signed_in_customer(self, has_a_cart):
        user = UserAccountFactory(num_addresses=0)
        if has_a_cart:
            _cart((_product(), 1), user=user)
        product = _product()

        response = _set(_signed_in(user), _line(product, 2))

        assert response.status_code == status.HTTP_200_OK
        cart = Cart.objects.get()
        assert (cart.user, _units(cart)) == (user, {product.pk: 2})

    @pytest.mark.parametrize("has_a_cart", [True, False])
    def test_a_signed_in_customer_whose_header_names_an_old_guest_cart(
        self, has_a_cart
    ):
        user = UserAccountFactory(num_addresses=0)
        if has_a_cart:
            _cart((_product(), 1), user=user)
        product = _product()
        client = APIClient(
            headers={"Accept-Language": "en", "X-Cart-Id": str(uuid.uuid4())}
        )
        client.force_authenticate(user)

        response = _set(client, _line(product, 2))

        assert response.status_code == status.HTTP_200_OK
        cart = Cart.objects.get()
        assert response.json()["uuid"] == str(cart.uuid)
        assert (cart.user, _units(cart)) == (user, {product.pk: 2})

    def test_the_agents_token_reaches_its_shoppers_cart_and_no_other(self):
        product = _product()
        cart = _cart((_product(), 1), user=UserAccountFactory(num_addresses=0))
        named = _cart((_product(), 1))
        others = _rows(named)

        response = _set(
            _agent(cart, **{"X-Cart-Id": str(named.uuid)}), _line(product, 2)
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["uuid"] == str(cart.uuid)
        assert _units(cart) == {product.pk: 2}
        assert _rows(named) == others

    def test_a_token_that_is_refused_writes_to_no_cart(self):
        cart = _cart((_product(), 1))
        before = _rows(cart)
        client = APIClient(
            headers={"X-Cart-Token": "unknown", "X-Cart-Id": str(cart.uuid)}
        )

        response = _set(client, _line(_product()))

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert _rows(cart) == before
        assert Cart.objects.count() == 1

    def test_a_member_of_the_stores_staff_is_a_visitor(self):
        """Signed in with the browser's session, as in the admin: the list
        goes to a visitor's cart, for they own no rows on the store."""
        tenant = store_tenant("staff_list")
        staff = store_staff(tenant)
        client = APIClient(headers={"Accept-Language": "en"})
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
        product = _product()
        previous = bind_store_tenant(tenant)
        try:
            response = _set(client, _line(product, 2))
        finally:
            unbind_store_tenant(previous)

        assert response.status_code == status.HTTP_200_OK, response.json()
        cart = Cart.objects.get(uuid=response.json()["uuid"])
        assert cart.user is None
        assert _units(cart) == {product.pk: 2}

    @pytest.mark.parametrize("signed_in", [True, False])
    def test_a_customers_cart_is_not_a_strangers_by_its_id(self, signed_in):
        product = _product()
        theirs = _cart(
            (_product(), 1), user=UserAccountFactory(num_addresses=0)
        )
        before = _rows(theirs)
        stranger = _guest(theirs)
        if signed_in:
            stranger.force_authenticate(UserAccountFactory(num_addresses=0))

        response = _set(stranger, _line(product, 2))

        assert _rows(theirs) == before
        if signed_in:
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["uuid"] != str(theirs.uuid)
            own = Cart.objects.exclude(pk=theirs.pk).get()
            assert _units(own) == {product.pk: 2}
        else:
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "cart_not_found"
            assert Cart.objects.count() == 1


class TestWhereTheCartCameFrom:
    INSTAGRAM = {"utmSource": "ig", "utmMedium": "social"}

    def _source(self, cart: Cart) -> str:
        return CartAttribution.objects.get(cart=cart).source

    def test_it_stays_when_none_of_its_lines_do(self):
        cart = _cart((_product(), 1))
        CartAttribution.objects.create(
            cart=cart, source_type=OrderSourceType.PAID, source="google"
        )
        before = CartAttribution.objects.values().get()

        response = _set(
            _guest(cart), _line(_product()), attribution=self.INSTAGRAM
        )

        assert response.status_code == status.HTTP_200_OK
        assert CartAttribution.objects.values().get() == before

    def test_a_list_that_fills_an_empty_cart_is_its_first_touch(self):
        cart = _cart()

        _set(_guest(cart), _line(_product()), attribution=self.INSTAGRAM)

        assert self._source(cart) == "instagram"

    def test_a_cart_that_was_emptied_starts_over(self):
        cart = _cart((_product(), 1))
        CartAttribution.objects.create(
            cart=cart, source_type=OrderSourceType.PAID, source="google"
        )
        client = _guest(cart)

        _set(client, attribution=self.INSTAGRAM)
        emptied = self._source(cart)
        _set(client, _line(_product()), attribution=self.INSTAGRAM)

        assert (emptied, self._source(cart)) == ("google", "instagram")

    def test_an_empty_list_for_an_empty_cart_is_no_touch(self):
        cart = _cart()

        response = _set(_guest(cart), attribution=self.INSTAGRAM)

        assert response.status_code == status.HTTP_200_OK
        assert not CartAttribution.objects.exists()


@pytest.mark.parametrize(
    ("throttle", "signed_in"),
    [(CartMutationAnonThrottle, False), (CartMutationThrottle, True)],
)
def test_a_list_is_one_write_for_the_throttle(monkeypatch, throttle, signed_in):
    """A cart's changes of a minute, and a list of many lines is one."""
    monkeypatch.setattr(
        throttle,
        "THROTTLE_RATES",
        {**throttle.THROTTLE_RATES, throttle.scope: "2/minute"},
    )
    user = UserAccountFactory(num_addresses=0) if signed_in else None
    cart = _cart(user=user)
    client = _signed_in(user) if signed_in else _guest(cart)
    products = _products(5)

    answers = [
        _set(client, *(_line(product, n) for product in products)).status_code
        for n in (1, 2, 3)
    ]

    assert answers == [200, 200, 429]
    assert _units(cart) == {product.pk: 2 for product in products}


@pytest.mark.django_db(transaction=True)
def test_two_lists_at_once_never_mix(monkeypatch):
    """The second waits for the first, then takes its place as a whole. It
    comes when the first has read the cart's lines and written none: on an
    empty cart, where no line is there to wait for."""
    first, second = _products(2)
    cart = _cart()
    answers: list[_MonkeyPatchedResponse] = []
    failures: list[BaseException] = []
    others: list[Worker] = []
    waited: list[bool] = []
    capture = CartAttributionService.capture

    def capture_once_the_second_came(*args, **kwargs):
        if not others:
            others.append(
                in_thread(
                    lambda: answers.append(
                        _set(_guest(cart), _line(second, 2))
                    ),
                    failures,
                )
            )
            waited.append(others[0].blocked_within(20))
        return capture(*args, **kwargs)

    monkeypatch.setattr(
        CartAttributionService, "capture", capture_once_the_second_came
    )

    answer = _set(_guest(cart), _line(first))
    others[0].finish(timeout=60)

    assert not failures, failures
    assert answer.status_code == status.HTTP_200_OK
    # Drawn once the second may write: one whole list, whichever it is.
    assert [line["product"]["id"] for line in answer.json()["items"]] in (
        [first.pk],
        [second.pk],
    )
    assert waited == [True]
    assert [answer.status_code for answer in answers] == [status.HTTP_200_OK]
    assert _units(cart) == {second.pk: 2}


@pytest.mark.django_db(transaction=True)
def test_the_answer_is_drawn_when_the_locks_are_gone(monkeypatch):
    """Drawing a long cart takes longer than writing it, and the cart's
    checkout, its payment's settlement and a merge wait for its row."""
    held: list[bool] = []
    load = CartService.load_for_detail

    def watched(cart):
        held.append(connection.in_atomic_block)
        return load(cart)

    monkeypatch.setattr(CartService, "load_for_detail", staticmethod(watched))

    response = _set(_guest(_cart()), _line(_product()))

    assert response.status_code == status.HTTP_200_OK
    assert held == [False]


def test_a_cart_gone_before_its_answer_is_drawn_is_not_found(monkeypatch):
    """A merge or a paid order can take it once the locks are gone."""
    cart = _cart()
    load = CartService.load_for_detail

    def taken_first(cart):
        Cart.objects.filter(pk=cart.pk).delete()
        return load(cart)

    monkeypatch.setattr(
        CartService, "load_for_detail", staticmethod(taken_first)
    )

    response = _set(_guest(cart), _line(_product()))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "cart_not_found"


@pytest.mark.parametrize("signal", [pre_save, post_save], ids=["pre", "post"])
def test_nothing_listens_for_a_cart_line(signal):
    """A whole list is written in bulk, which sends no signals. A receiver of
    a line's save would miss it: write the lines another way before adding
    one."""

    def receivers(sender: type) -> set[object]:
        return {
            receiver
            for kind in signal._live_receivers(sender)
            for receiver in kind
        }

    assert receivers(CartItem) == receivers(object)
