"""``POST /api/v1/cart/claim``: a link that names a guest cart (the checkout
reminder's, the shopping assistant's) adds its products to the cart the shopper
already has, which is the one kept.
"""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from cart.factories import CartItemFactory
from cart.models import Cart, CheckoutVisit
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.inventory.reservations import StockReservations
from order.models import Order
from order.models.stock_reservation import StockReservation
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from promotion.enum import PromotionTrigger
from promotion.factories.promotion import PromotionFactory
from promotion.models import CartPromotionCode, PromotionCode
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


def _consented(cart: Cart, email: str) -> None:
    visit = left_checkout(cart)
    visit.email = email
    visit.consented_at = visit.checkout_at
    visit.save()


def _lines(cart: Cart) -> dict[int, int]:
    return dict(cart.items.values_list("product_id", "quantity"))


def _coupon(cart: Cart, code: str) -> None:
    CartPromotionCode.objects.create(
        cart=cart,
        code=PromotionCode.objects.create(
            promotion=PromotionFactory(trigger=PromotionTrigger.CODE), code=code
        ),
    )


def _codes(cart: Cart) -> list[str]:
    return list(cart.applied_codes.values_list("code__code", flat=True))


def _waiting_order(cart: Cart, product, quantity: int) -> Order:
    """A guest's order made from *cart*, awaiting its online payment."""
    order = OrderFactory(
        user=None,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
        pay_way=PayWayFactory(settlement=PaySettlement.ONLINE),
        metadata={
            "cart_snapshot": {"cart_uuid": str(cart.uuid)},
            "checkout_fingerprint": {"lines": {str(product.id): quantity}},
        },
    )
    assert Order.objects.awaiting_online_payment().filter(pk=order.pk).exists()
    return Order.objects.get(pk=order.pk)


class TestAGuestWithProducts:
    def test_their_own_cart_is_kept_and_takes_the_links_products(self):
        one, two = _product(), _product()
        link, own = _cart((one, 1)), _cart((two, 2))

        response = _claim(link.uuid, own=own)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["merged"] is True
        assert body["cart"]["uuid"] == str(own.uuid)
        assert {
            line["product"]["id"]: line["quantity"]
            for line in body["cart"]["items"]
        } == {one.id: 1, two.id: 2}
        assert _lines(own) == {one.id: 1, two.id: 2}
        assert not Cart.objects.filter(pk=link.pk).exists()

    def test_the_same_product_adds_up_to_the_stock_and_no_more(self):
        scarce, plenty = _product(stock=5), _product()
        link = _cart((scarce, 4), (plenty, 1))
        own = _cart((scarce, 3), (plenty, 2))

        _claim(link.uuid, own=own)

        assert _lines(own) == {scarce.id: 5, plenty.id: 3}

    def test_the_stock_held_for_the_links_cart_follows(self):
        product = _product(stock=3)
        link, own = _cart((product, 3)), _cart((_product(), 1))
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=3,
            session_id=str(link.uuid),
            user_id=None,
        )

        _claim(link.uuid, own=own)

        assert StockReservation.objects.get(product=product).session_id == str(
            own.uuid
        )

    def test_the_links_unpaid_order_follows(self):
        product = _product()
        link, own = _cart((product, 1)), _cart((_product(), 1))
        order = _waiting_order(link, product, 1)

        _claim(link.uuid, own=own)

        order.refresh_from_db()
        assert order.metadata["cart_snapshot"]["cart_uuid"] == str(own.uuid)

    def test_the_consent_for_their_own_cart_stands(self):
        own, link = _cart((_product(), 1)), _cart((_product(), 1))
        _consented(own, "own@example.com")
        _consented(link, "link@example.com")

        response = _claim(link.uuid, own=own)

        assert response.json()["cart"]["checkoutReminderRequested"] is True
        assert list(CheckoutVisit.objects.values_list("cart_id", "email")) == [
            (own.pk, "own@example.com")
        ]

    def test_the_links_consent_was_not_given_for_their_cart(self):
        own, link = _cart((_product(), 1)), _cart((_product(), 1))
        _consented(link, "link@example.com")

        response = _claim(link.uuid, own=own)

        assert response.json()["cart"]["checkoutReminderRequested"] is False
        assert not CheckoutVisit.objects.exists()

    @pytest.mark.parametrize(
        ("mine", "links", "kept"),
        [
            ("MINE", "LINKS", ["MINE"]),
            (None, "LINKS", ["LINKS"]),
            ("MINE", None, ["MINE"]),
        ],
    )
    def test_one_code_is_left(self, mine, links, kept):
        own, link = _cart((_product(), 1)), _cart((_product(), 1))
        if mine:
            _coupon(own, mine)
        if links:
            _coupon(link, links)

        _claim(link.uuid, own=own)

        assert _codes(own) == kept

    def test_a_link_whose_cart_was_emptied_adds_nothing(self):
        product = _product()
        link, own = _cart(), _cart((product, 2))

        response = _claim(link.uuid, own=own)

        assert response.json()["merged"] is False
        assert _lines(own) == {product.id: 2}

    def test_the_link_opened_again_answers_their_cart(self):
        one, two = _product(), _product()
        link, own = _cart((one, 1)), _cart((two, 2))
        _claim(link.uuid, own=own)

        response = _claim(link.uuid, own=own)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["merged"] is False
        assert response.json()["cart"]["uuid"] == str(own.uuid)
        assert _lines(own) == {one.id: 1, two.id: 2}


class TestAGuestWithNone:
    @pytest.mark.parametrize("own", ["none", "empty", "gone"])
    def test_they_go_on_with_the_links_cart(self, own):
        product = _product()
        link = _cart((product, 1))
        mine = None if own == "none" else _cart()
        if own == "gone":
            Cart.objects.filter(pk=mine.pk).delete()

        response = _claim(link.uuid, own=mine)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["merged"] is False
        assert response.json()["cart"]["uuid"] == str(link.uuid)
        assert _lines(link) == {product.id: 1}

    def test_the_links_reminders_go_on(self):
        set_reminder_hours(1, 24)
        link = _cart((_product(), 1))
        visit = left_checkout(link)

        _claim(link.uuid, own=_cart())

        assert CheckoutVisit.objects.get().sequence == visit.sequence

    def test_the_link_opened_again_changes_nothing(self):
        product = _product()
        link = _cart((product, 1))

        for own in (None, link):
            response = _claim(link.uuid, own=own)
            assert response.json()["merged"] is False
            assert response.json()["cart"]["uuid"] == str(link.uuid)
        assert _lines(link) == {product.id: 1}


class TestALinkThatOpensNothing:
    @pytest.mark.parametrize("own", ["none", "empty"])
    @pytest.mark.parametrize("link", ["gone", "an account's"])
    def test_with_nothing_to_show_it_is_a_404(self, link, own):
        other = _cart((_product(), 1), user=UserAccountFactory(num_addresses=0))

        response = _claim(
            uuid.uuid4() if link == "gone" else other.uuid,
            own=_cart() if own == "empty" else None,
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "cart_not_found"
        assert other.items.count() == 1

    def test_an_accounts_cart_never_comes_with_it(self):
        product = _product()
        own = _cart((product, 2))
        other = _cart((_product(), 1), user=UserAccountFactory(num_addresses=0))

        response = _claim(other.uuid, own=own)

        assert response.json()["cart"]["uuid"] == str(own.uuid)
        assert _lines(own) == {product.id: 2}
        assert other.items.count() == 1

    def test_a_malformed_one_is_a_400(self):
        assert _claim("nonsense").status_code == status.HTTP_400_BAD_REQUEST


class TestASignedInShopper:
    @pytest.fixture
    def user(self):
        return UserAccountFactory(num_addresses=0)

    @pytest.mark.parametrize("empty", [False, True])
    def test_their_own_cart_takes_the_links_in(self, user, empty):
        one, two = _product(), _product()
        link = _cart((one, 1))
        own = _cart(*([] if empty else [(two, 2)]), user=user)

        response = _claim(link.uuid, own=own, user=user)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["merged"] is not empty
        assert body["cart"]["uuid"] == str(own.uuid)
        assert _lines(own) == ({one.id: 1} if empty else {one.id: 1, two.id: 2})
        assert not Cart.objects.filter(pk=link.pk).exists()

    def test_with_no_cart_yet_they_get_one(self, user):
        product = _product()
        link = _cart((product, 1))

        response = _claim(link.uuid, user=user)

        assert response.json()["merged"] is False
        assert _lines(Cart.objects.get(user=user)) == {product.id: 1}

    def test_a_link_opened_as_a_guest_answers_the_accounts_cart(self, user):
        """The sign-in took the link's cart in, so the link names none."""
        product = _product()
        link = _cart((product, 1))
        _claim(link.uuid)
        signed_in = APIClient()
        signed_in.force_authenticate(user)
        signed_in.get("/api/v1/cart", headers={"X-Cart-Id": str(link.uuid)})
        assert not Cart.objects.filter(pk=link.pk).exists()

        response = _claim(link.uuid, own=link, user=user)

        assert response.status_code == status.HTTP_200_OK
        account = Cart.objects.get(user=user)
        assert response.json()["cart"]["uuid"] == str(account.uuid)
        assert _lines(account) == {product.id: 1}

    def test_a_dead_link_makes_no_cart_for_an_account_without_one(self, user):
        response = _claim(uuid.uuid4(), user=user)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not Cart.objects.filter(user=user).exists()


class TestTheSignInMerge:
    """What the claim shares with it (``CartService.merge_carts``)."""

    def _sign_in(self, guest: Cart, user) -> None:
        client = APIClient()
        client.force_authenticate(user)
        response = client.get(
            "/api/v1/cart", headers={"X-Cart-Id": str(guest.uuid)}
        )
        assert response.status_code == status.HTTP_200_OK

    @pytest.mark.parametrize(
        ("account", "kept"), [(None, ["GUESTS"]), ("ACCOUNT", ["ACCOUNT"])]
    )
    def test_a_guests_code_follows_unless_the_account_has_one(
        self, account, kept
    ):
        user = UserAccountFactory(num_addresses=0)
        guest, own = _cart((_product(), 1)), _cart(user=user)
        _coupon(guest, "GUESTS")
        if account:
            _coupon(own, account)

        self._sign_in(guest, user)

        assert _codes(own) == kept

    def test_an_order_that_moves_lifts_the_stock_cap_once(self):
        """2 left, and 2 more out of the stock for the guest's unpaid
        order: 4 can be theirs, not 6."""
        user = UserAccountFactory(num_addresses=0)
        product = _product(stock=2)
        guest, own = _cart((product, 5)), _cart((product, 5), user=user)
        _waiting_order(guest, product, 2)

        self._sign_in(guest, user)

        assert _lines(own) == {product.id: 4}


@pytest.mark.django_db(transaction=True)
def test_the_link_opened_twice_at_once_adds_the_lines_once():
    one, two = _product(), _product()
    link, own = _cart((one, 1)), _cart((two, 2))

    results, failures = race(lambda: _claim(link.uuid, own=own).status_code)

    assert not failures
    assert results == [status.HTTP_200_OK] * 2
    assert _lines(own) == {one.id: 1, two.id: 2}


@pytest.mark.django_db(transaction=True)
def test_two_carts_claiming_each_other_lose_no_line():
    """The first request deletes the cart the second one has: that one goes
    on with the cart that holds it all."""
    one, two = _product(), _product()
    first, second = _cart((one, 1)), _cart((two, 2))
    links = iter([(first, second), (second, first)])

    def claim() -> int:
        link, own = next(links)
        return _claim(link.uuid, own=own).status_code

    results, failures = race(claim)

    assert not failures
    assert results == [status.HTTP_200_OK] * 2
    [kept] = Cart.objects.all()
    assert _lines(kept) == {one.id: 1, two.id: 2}
