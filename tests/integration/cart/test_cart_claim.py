"""``POST /api/v1/cart/claim``: a link that names a guest cart (the checkout
reminder's, the shopping assistant's) opens it beside the cart the shopper
already has, and neither is lost.
"""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from cart.factories import CartItemFactory
from cart.models import Cart, CheckoutVisit
from order.inventory.reservations import StockReservations
from order.models.stock_reservation import StockReservation
from product.factories import ProductFactory
from tests.utils.checkout_reminders import left_checkout, set_reminder_hours
from tests.utils.concurrency import race
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

URL = "/api/v1/cart/claim"


@pytest.fixture(autouse=True)
def _cart_on(db):
    switch_store_settings(CART_ENABLED=True, CATALOGUE_ENABLED=True)


def _product(stock: int = 50):
    return ProductFactory(active=True, stock=stock, num_images=0, num_reviews=0)


def _cart(*lines, user=None) -> Cart:
    # Not ``CartFactory``: it hands a second guest the first one's cart.
    cart = Cart.objects.create(user=user)
    for product, quantity in lines:
        CartItemFactory(cart=cart, product=product, quantity=quantity)
    return cart


def _claim(link, *, own: Cart | None = None, user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client.post(
        URL,
        {"uuid": str(link)},
        format="json",
        headers={"X-Cart-Id": str(own.uuid)} if own else {},
    )


def _lines(cart: Cart) -> dict[int, int]:
    return dict(cart.items.values_list("product_id", "quantity"))


class TestAGuest:
    def test_both_carts_end_in_the_links(self):
        one, two = _product(), _product()
        link, own = _cart((one, 1)), _cart((two, 2))

        response = _claim(link.uuid, own=own)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["merged"] is True
        assert body["cart"]["uuid"] == str(link.uuid)
        assert {
            line["product"]["id"]: line["quantity"]
            for line in body["cart"]["items"]
        } == {one.id: 1, two.id: 2}
        assert _lines(link) == {one.id: 1, two.id: 2}
        assert not Cart.objects.filter(pk=own.pk).exists()

    def test_the_same_product_adds_up_to_the_stock_and_no_more(self):
        scarce, plenty = _product(stock=5), _product()
        link = _cart((scarce, 4), (plenty, 1))
        own = _cart((scarce, 3), (plenty, 2))

        _claim(link.uuid, own=own)

        assert _lines(link) == {scarce.id: 5, plenty.id: 3}

    def test_the_stock_held_for_the_own_cart_follows(self):
        product = _product(stock=3)
        link, own = _cart((_product(), 1)), _cart((product, 3))
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=3,
            session_id=str(own.uuid),
            user_id=None,
        )

        _claim(link.uuid, own=own)

        assert StockReservation.objects.get(product=product).session_id == str(
            link.uuid
        )

    @pytest.mark.parametrize("own", ["none", "empty", "gone"])
    def test_with_nothing_of_their_own_it_is_not_a_merge(self, own):
        product = _product()
        link = _cart((product, 1))
        mine = None if own == "none" else _cart()
        if own == "gone":
            Cart.objects.filter(pk=mine.pk).delete()

        response = _claim(link.uuid, own=mine)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["merged"] is False
        assert _lines(link) == {product.id: 1}

    def test_a_link_whose_cart_was_emptied_keeps_the_own_products(self):
        product = _product()
        link, own = _cart(), _cart((product, 2))

        response = _claim(link.uuid, own=own)

        assert response.json()["merged"] is False
        assert _lines(link) == {product.id: 2}

    def test_the_link_opened_again_changes_nothing(self):
        one, two = _product(), _product()
        link, own = _cart((one, 1)), _cart((two, 2))
        _claim(link.uuid, own=own)

        for again in (link, own, None):
            response = _claim(link.uuid, own=again)
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["merged"] is False
        assert _lines(link) == {one.id: 1, two.id: 2}

    def test_the_links_reminders_go_on(self):
        set_reminder_hours(1, 24)
        link, own = _cart((_product(), 1)), _cart((_product(), 1))
        visit = left_checkout(link)

        _claim(link.uuid, own=own)

        assert CheckoutVisit.objects.get().sequence == visit.sequence


class TestALinkThatOpensNothing:
    @pytest.mark.parametrize("link", ["gone", "an account's"])
    def test_the_own_cart_is_as_it_was(self, link):
        product = _product()
        own = _cart((product, 2))
        other = _cart((_product(), 1), user=UserAccountFactory(num_addresses=0))

        response = _claim(
            uuid.uuid4() if link == "gone" else other.uuid, own=own
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "cart_not_found"
        assert _lines(own) == {product.id: 2}
        assert other.items.count() == 1

    def test_a_malformed_one_is_a_400(self):
        assert _claim("nonsense").status_code == status.HTTP_400_BAD_REQUEST


class TestASignedInShopper:
    def test_their_own_cart_takes_the_links_in(self):
        user = UserAccountFactory(num_addresses=0)
        one, two = _product(), _product()
        link, own = _cart((one, 1)), _cart((two, 2), user=user)

        response = _claim(link.uuid, own=own, user=user)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["merged"] is True
        assert body["cart"]["uuid"] == str(own.uuid)
        assert _lines(own) == {one.id: 1, two.id: 2}
        assert not Cart.objects.filter(pk=link.pk).exists()

    def test_with_no_cart_yet_they_get_one(self):
        user = UserAccountFactory(num_addresses=0)
        product = _product()
        link = _cart((product, 1))

        response = _claim(link.uuid, user=user)

        assert response.json()["merged"] is False
        assert _lines(Cart.objects.get(user=user)) == {product.id: 1}


@pytest.mark.django_db(transaction=True)
def test_the_link_opened_twice_at_once_adds_the_lines_once():
    one, two = _product(), _product()
    link, own = _cart((one, 1)), _cart((two, 2))

    results, failures = race(lambda: _claim(link.uuid, own=own).status_code)

    assert not failures
    assert results == [status.HTTP_200_OK] * 2
    assert _lines(link) == {one.id: 1, two.id: 2}


@pytest.mark.django_db(transaction=True)
def test_two_carts_claiming_each_other_lose_no_line():
    """One request deletes the cart the other keeps: that one answers as
    for a link that opens nothing, and the lines are all in one cart."""
    one, two = _product(), _product()
    first, second = _cart((one, 1)), _cart((two, 2))
    links = iter([(first, second), (second, first)])

    def claim() -> int:
        link, own = next(links)
        return _claim(link.uuid, own=own).status_code

    results, failures = race(claim)

    assert not failures
    assert status.HTTP_200_OK in results
    [kept] = Cart.objects.all()
    assert _lines(kept) == {one.id: 1, two.id: 2}
