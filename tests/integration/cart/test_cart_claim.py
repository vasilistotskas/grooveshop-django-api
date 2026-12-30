"""``POST /api/v1/cart/claim``: a link that names a guest cart (the checkout
reminder's, the shopping assistant's) adds its products to the cart the shopper
already has, which is the one kept.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from knox.models import get_token_model
from rest_framework import status
from rest_framework.test import APIClient

from cart.agent_token import mint_cart_token
from cart.factories import CartItemFactory
from cart.models import Cart, CheckoutVisit
from cart.serializers.cart import CartSerializer
from cart.services import CartService
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.inventory.reservations import StockReservations
from order.models import Order
from order.models.stock_reservation import StockReservation
from order.payments.cart_clear import (
    clear_locked_cart_for_order,
    lock_cart_for_order_id,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from promotion.enum import TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import CartPromotionCode, PromotionCode
from tests.utils.checkout_reminders import left_checkout, set_reminder_hours
from tests.utils.concurrency import in_thread, race, wait_for_a_blocked_backend
from tests.utils.staff import store_staff, store_tenant
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

URL = reverse("cart-claim")
DAY = timedelta(days=1)
LEFT_OUT = (
    "Some products were left out because your cart can hold up to 1 "
    "different products."
)


@pytest.fixture(autouse=True)
def _cart_on(db):
    switch_store_settings(
        CART_ENABLED=True, CATALOGUE_ENABLED=True, PROMOTIONS_ENABLED=True
    )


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


def _coupon(cart: Cart, code: str, *, assigned_to=None, **promotion) -> None:
    CartPromotionCode.objects.create(
        cart=cart,
        code=PromotionCode.objects.create(
            promotion=PromotionFactory(**promotion),
            code=code,
            assigned_to=assigned_to,
        ),
    )


def _sign_in(guest: Cart, user) -> None:
    client = APIClient()
    client.force_authenticate(user)
    response = client.get(
        reverse("cart-detail"), headers={"X-Cart-Id": str(guest.uuid)}
    )
    assert response.status_code == status.HTTP_200_OK


def _service_of(cart: Cart) -> CartService:
    """As a guest's request with *cart* has it."""
    request = RequestFactory().get("/", HTTP_X_CART_ID=str(cart.uuid))
    request.user = AnonymousUser()
    return CartService(request)


def _claim_signed_in(link: Cart, user) -> None:
    assert _claim(link.uuid, user=user).status_code == status.HTTP_200_OK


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
        ("held", "linked", "left", "merged"),
        [(5, 1, 5, False), (4, 3, 5, True), (6, 1, 5, False)],
    )
    def test_merged_says_whether_the_stock_left_room(
        self, held, linked, left, merged
    ):
        product = _product(stock=5)
        link, own = _cart((product, linked)), _cart((product, held))

        response = _claim(link.uuid, own=own)

        assert response.json()["merged"] is merged
        assert _lines(own) == {product.id: left}

    def test_merged_counts_a_new_product_beside_a_full_one(self):
        full, new = _product(stock=5), _product()
        link, own = _cart((full, 1), (new, 1)), _cart((full, 5))

        assert _claim(link.uuid, own=own).json()["merged"] is True
        assert _lines(own) == {full.id: 5, new.id: 1}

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
            assert mine is not None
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

    @pytest.mark.parametrize("empty", [False, True])
    def test_a_link_in_the_header_too_says_what_the_request_did(
        self, user, empty
    ):
        """The cart in X-Cart-Id joins the account's before the claim runs."""
        one, two = _product(), _product()
        link = _cart((one, 1))
        own = _cart(*([] if empty else [(two, 2)]), user=user)

        first = _claim(link.uuid, own=link, user=user).json()
        again = _claim(link.uuid, own=link, user=user).json()

        assert (first["merged"], again["merged"]) == (not empty, False)
        assert first["cart"]["uuid"] == again["cart"]["uuid"] == str(own.uuid)
        assert _lines(own) == ({one.id: 1} if empty else {one.id: 1, two.id: 2})

    def test_another_cart_in_the_header_is_not_the_links(self, user):
        """It joins the account's too, but the link was gone before."""
        header = _cart((_product(), 1))
        _cart((_product(), 1), user=user)

        response = _claim(uuid.uuid4(), own=header, user=user)

        assert response.json()["merged"] is False

    def test_a_cart_another_request_made_meanwhile_is_theirs(self, user):
        """The same click sent twice, by an account with no cart yet: the
        second request looked for one before the first had made it."""
        product = _product()
        link = _cart((product, 1))
        request = RequestFactory().post(URL)
        request.user = user
        second = CartService(request)
        assert second.cart is None
        _claim(link.uuid, user=user)

        claimed = second.claim(link.uuid)

        assert claimed == (Cart.objects.get(user=user), False)

    def test_a_dead_link_makes_no_cart_for_an_account_without_one(self, user):
        response = _claim(uuid.uuid4(), user=user)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not Cart.objects.filter(user=user).exists()


#: What makes a code what the tests below call it. The carts hold a few cheap
#: products of no category.
CODES = {
    "works": {},
    "is over": {"starts_at": -60, "ends_at": -30},
    "needs more": {"min_subtotal": Money(Decimal(100_000), "EUR")},
    "is another's": {},
    "is for other products": {"target_scope": TargetScope.PRODUCTS},
}


@pytest.mark.parametrize("merge", [_sign_in, _claim_signed_in])
class TestTheCodeOfAMergedCart:
    """``CouponService.merge``: one code is left, never the merged cart's when
    an order would be refused for it."""

    def _attach(self, cart: Cart, code: str, kind: str | None) -> None:
        if kind is None:
            return
        terms = {
            name: timezone.now() + value * DAY
            if name.endswith("_at")
            else value
            for name, value in CODES[kind].items()
        }
        if kind == "is another's":
            terms["assigned_to"] = UserAccountFactory(num_addresses=0)
        _coupon(cart, code, **terms)

    @pytest.mark.parametrize(
        ("own", "guests", "left"),
        [
            (None, "works", "GUESTS"),
            (None, "is for other products", "GUESTS"),
            (None, "is another's", None),
            (None, "is over", None),
            (None, "needs more", None),
            ("works", None, "OWN"),
            ("works", "works", "OWN"),
            ("is for other products", "works", "OWN"),
            ("is over", "works", "GUESTS"),
            ("is another's", "works", "GUESTS"),
            ("needs more", "works", "GUESTS"),
            ("needs more", "is over", "OWN"),
            ("is over", "is another's", "OWN"),
            ("is over", None, "OWN"),
        ],
    )
    def test_which_code_is_left(self, merge, own, guests, left):
        user = UserAccountFactory(num_addresses=0)
        one, two = _product(), _product()
        guest, account = _cart((one, 1)), _cart((two, 1), user=user)
        self._attach(account, "OWN", own)
        self._attach(guest, "GUESTS", guests)
        before = list(account.applied_codes.values_list("pk", flat=True))

        merge(guest, user)

        assert _codes(account) == ([left] if left else [])
        if left == "OWN":
            kept = list(account.applied_codes.values_list("pk", flat=True))
            assert kept == before
        # Whatever became of the codes, the products were merged.
        assert _lines(account) == {one.id: 1, two.id: 1}
        assert not Cart.objects.filter(pk=guest.pk).exists()

    def test_a_minimum_is_judged_on_the_merged_products(self, merge):
        """Neither cart reaches it alone."""
        user = UserAccountFactory(num_addresses=0)
        product = _product()
        guest, account = _cart((product, 1)), _cart((product, 1), user=user)
        price = product.final_price.amount
        _coupon(account, "OWN", min_subtotal=Money(price * 2, "EUR"))
        _coupon(guest, "GUESTS")

        merge(guest, user)

        assert _codes(account) == ["OWN"]

    def test_a_code_that_cannot_be_judged_is_left_behind(self, merge):
        switch_store_settings(PROMOTIONS_ENABLED=False)
        user = UserAccountFactory(num_addresses=0)
        guest, account = _cart((_product(), 1)), _cart(user=user)
        _coupon(guest, "GUESTS")

        merge(guest, user)

        assert _codes(account) == []

    def test_no_code_joins_a_cart_left_without_products(self, merge):
        user = UserAccountFactory(num_addresses=0)
        guest, account = _cart(), _cart(user=user)
        _coupon(guest, "GUESTS")

        merge(guest, user)

        assert _codes(account) == []


class TestTheCodeOfAGuestsMergedCart:
    def test_it_is_judged_as_when_a_guest_types_it(self):
        """Nobody knows who they are yet: the checkout does."""
        own, link = _cart((_product(), 1)), _cart((_product(), 1))
        _coupon(link, "LINKS", assigned_to=UserAccountFactory(num_addresses=0))

        _claim(link.uuid, own=own)

        assert _codes(own) == ["LINKS"]

    def test_one_that_is_over_gives_way(self):
        own, link = _cart((_product(), 1)), _cart((_product(), 1))
        _coupon(own, "MINE", ends_at=timezone.now() - DAY)
        _coupon(link, "LINKS")

        _claim(link.uuid, own=own)

        assert _codes(own) == ["LINKS"]


class TestTheSignInMerge:
    """What the claim shares with it (``CartService.merge_carts``)."""

    @pytest.mark.parametrize("claim", [False, True])
    def test_only_new_products_that_fit_join_the_cart(self, settings, claim):
        settings.CART_MAX_LINES = 2
        user = UserAccountFactory()
        shared, first, extra = _product(), _product(), _product()
        own = _cart((shared, 2), user=user)
        guest = _cart((first, 1), (extra, 3), (shared, 1))
        order = _waiting_order(guest, extra, 1)
        StockReservations.reserve_stock(
            product_id=extra.id,
            quantity=1,
            session_id=str(guest.uuid),
            user_id=None,
        )
        client = APIClient()
        client.force_authenticate(user)
        if claim:
            response = client.post(
                URL,
                {"uuid": str(guest.uuid)},
                format="json",
                HTTP_ACCEPT_LANGUAGE="en",
            )
        else:
            response = client.get(
                reverse("cart-detail"),
                HTTP_X_CART_ID=str(guest.uuid),
                HTTP_ACCEPT_LANGUAGE="en",
            )

        assert response.status_code == status.HTTP_200_OK
        assert _lines(own) == {shared.id: 3, first.id: 1}
        body = response.json()
        cart = body["cart"] if claim else body
        assert cart["mergeWarning"] == LEFT_OUT.replace("1", "2")
        assert not Cart.objects.filter(pk=guest.pk).exists()
        order.refresh_from_db()
        assert order.metadata["cart_snapshot"] == {
            "cart_uuid": str(own.uuid),
            "units_brought": {},
        }
        assert StockReservation.objects.get(product=extra).consumed is True

    @pytest.fixture
    def left_out(self, settings):
        """A signed-in shopper with a full cart, and a guest's cart of theirs
        that brings one product more."""
        settings.CART_MAX_LINES = 1
        user = UserAccountFactory(num_addresses=0)
        own, extra = _cart((_product(), 1), user=user), _product()
        guest = _cart((extra, 2))
        client = APIClient(headers={"Accept-Language": "en"})
        client.force_authenticate(user)
        return client, own, guest

    def _warning(self, client, **headers) -> str | None:
        response = client.get(reverse("cart-detail"), **headers)
        assert response.status_code == status.HTTP_200_OK
        return response.json()["mergeWarning"]

    @pytest.mark.parametrize(
        ("method", "url", "answers"),
        [
            ("post", reverse("cart-quote"), {200}),
            ("get", reverse("cart-coupons"), {200}),
            ("get", reverse("cart-item-list"), {200}),
            ("get", reverse("shipping-cart"), {200}),
            ("post", reverse("cart-item-list"), {400}),
        ],
        ids=["quote", "coupons", "lines", "delivery", "refused-add"],
    )
    def test_a_join_whose_answer_has_no_cart_is_told_by_the_next(
        self, left_out, method, url, answers
    ):
        client, _own, guest = left_out

        response = getattr(client, method)(
            url, {}, format="json", HTTP_X_CART_ID=str(guest.uuid)
        )

        assert response.status_code in answers
        assert not Cart.objects.filter(pk=guest.pk).exists()
        assert self._warning(client) == LEFT_OUT
        assert self._warning(client) is None

    def test_it_is_told_in_the_language_of_the_answer(self, left_out):
        client, _own, guest = left_out
        client.get(
            reverse("cart-item-list"),
            HTTP_X_CART_ID=str(guest.uuid),
            HTTP_ACCEPT_LANGUAGE="en",
        )

        assert self._warning(client, HTTP_ACCEPT_LANGUAGE="el") == (
            "Ορισμένα προϊόντα δεν προστέθηκαν γιατί το καλάθι σας χωράει "
            "έως 1 διαφορετικά προϊόντα."
        )

    def test_a_changed_line_tells_it_with_the_cart_it_answers(self, left_out):
        client, own, guest = left_out
        client.get(reverse("cart-item-list"), HTTP_X_CART_ID=str(guest.uuid))

        response = client.patch(
            reverse("cart-item-detail", args=[own.items.get().pk]),
            {"quantity": 2},
            format="json",
        )

        assert response.json()["cart"]["mergeWarning"] == LEFT_OUT
        assert self._warning(client) is None

    def test_a_claim_made_again_does_not_tell_it_again(self, left_out):
        client, own, guest = left_out
        answers = [
            client.post(
                URL,
                {"uuid": str(guest.uuid)},
                format="json",
                HTTP_X_CART_ID=str(own.uuid),
            ).json()
            for _time in range(2)
        ]

        assert [answer["cart"]["mergeWarning"] for answer in answers] == [
            LEFT_OUT,
            None,
        ]
        assert [answer["merged"] for answer in answers] == [False, False]

    def test_the_assistant_s_read_leaves_it_to_the_shopper(self, left_out):
        client, own, guest = left_out
        client.get(reverse("cart-item-list"), HTTP_X_CART_ID=str(guest.uuid))
        login, _token = get_token_model().objects.create(user=own.user)
        assistant = APIClient(
            headers={"X-Cart-Token": mint_cart_token(own, login)}
        )

        assert self._warning(assistant) is None
        assert self._warning(client) == LEFT_OUT

    def test_a_cart_joined_again_before_it_is_told_keeps_it(self, settings):
        """A guest's link left products out, then the guest signed in."""
        settings.CART_MAX_LINES = 1
        guest = _cart((_product(), 1))
        _service_of(guest).merge_carts(_cart((_product(), 1)), guest)
        user = UserAccountFactory(num_addresses=0)
        settings.CART_MAX_LINES = 5
        client = APIClient(headers={"Accept-Language": "en"})
        client.force_authenticate(user)

        assert self._warning(client, HTTP_X_CART_ID=str(guest.uuid)) == (
            LEFT_OUT.replace("1", "5")
        )

    def test_a_staff_list_of_carts_tells_nobody(self, left_out):
        client, _own, guest = left_out
        client.get(reverse("cart-item-list"), HTTP_X_CART_ID=str(guest.uuid))
        shown = CartSerializer(
            Cart.objects.for_list(),
            many=True,
            context={
                "request": None,
                "cart_service": _service_of(_cart()),
            },
        ).data

        assert {row["merge_warning"] for row in shown} == {None}
        assert self._warning(client) == LEFT_OUT

    def test_a_staff_list_leaves_it_to_the_cart_of_their_browser(
        self, settings, bind_tenant
    ):
        """A platform account owns no cart, but the request names the guest's
        one of the same browser, which is among the listed."""
        settings.CART_MAX_LINES = 1
        store = store_tenant("staff_cart")
        bind_tenant(store)
        browsers = _cart((_product(), 1))
        _service_of(browsers).merge_carts(_cart((_product(), 1)), browsers)
        named = {"HTTP_X_CART_ID": str(browsers.uuid)}
        staff = APIClient()
        staff.force_authenticate(store_staff(store))

        listed = staff.get(reverse("cart-list"), **named).json()["results"]

        assert [row["uuid"] for row in listed] == [str(browsers.uuid)]
        assert listed[0]["mergeWarning"] is None
        shopper = APIClient(headers={"Accept-Language": "en"})
        assert self._warning(shopper, **named) == LEFT_OUT

    def test_a_payment_after_it_takes_only_what_joined(self, settings):
        """The guest's unpaid order holds a product that joined the account's
        cart and one that did not fit, which the account added since."""
        settings.CART_MAX_LINES = 2
        user = UserAccountFactory(num_addresses=0)
        kept, joined, extra = _product(), _product(), _product()
        own = _cart((kept, 1), user=user)
        guest = _cart((joined, 2), (extra, 3))
        order = _waiting_order(guest, joined, 2)
        order.metadata["checkout_fingerprint"]["lines"][str(extra.pk)] = 3
        order.save(update_fields=["metadata"])
        _sign_in(guest, user)
        assert _lines(own) == {kept.id: 1, joined.id: 2}
        settings.CART_MAX_LINES = 5
        CartItemFactory(cart=own, product=extra, quantity=3)

        # As the settlement of its payment does.
        with transaction.atomic():
            cart = lock_cart_for_order_id(order.pk)
            order.refresh_from_db()
            clear_locked_cart_for_order(order, cart)

        assert _lines(own) == {kept.id: 1, extra.id: 3}

    def test_an_order_that_moves_lifts_the_stock_cap_once(self):
        """2 left, and 2 more out of the stock for the guest's unpaid
        order: 4 can be theirs, not 6."""
        user = UserAccountFactory(num_addresses=0)
        product = _product(stock=2)
        guest, own = _cart((product, 5)), _cart((product, 5), user=user)
        _waiting_order(guest, product, 2)

        _sign_in(guest, user)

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


@pytest.mark.django_db(transaction=True)
def test_an_account_without_a_cart_opens_the_link_twice_at_once():
    """Both requests make the account's cart: the second waits for the first
    and finds it, the link's products in it."""
    user, product = UserAccountFactory(num_addresses=0), _product()
    link = _cart((product, 1))
    answers: list[int] = []
    failures: list[BaseException] = []

    with transaction.atomic():
        assert _claim(link.uuid, user=user).status_code == status.HTTP_200_OK
        second = in_thread(
            lambda: answers.append(_claim(link.uuid, user=user).status_code),
            failures,
        )
        wait_for_a_blocked_backend(timeout=10)
    second.finish(timeout=30)

    assert not failures, failures
    assert answers == [status.HTTP_200_OK]
    assert _lines(Cart.objects.get(user=user)) == {product.id: 1}


@pytest.mark.django_db(transaction=True)
def test_an_account_whose_cart_is_ordered_meanwhile_gets_the_links_products():
    user, product = UserAccountFactory(num_addresses=0), _product()
    link, own = _cart((product, 1)), _cart((_product(), 1), user=user)
    answers: list[dict] = []
    failures: list[BaseException] = []

    with transaction.atomic():
        Cart.objects.select_for_update().get(pk=own.pk)
        claiming = in_thread(
            lambda: answers.append(_claim(link.uuid, user=user).json()),
            failures,
        )
        # It waits for the row, and the order takes the cart with it.
        wait_for_a_blocked_backend(timeout=10)
        own.delete()
    claiming.finish(timeout=30)

    assert not failures, failures
    account = Cart.objects.get(user=user)
    assert account.pk != own.pk
    [answer] = answers
    assert answer["merged"] is False
    assert answer["cart"]["uuid"] == str(account.uuid)
    assert _lines(account) == {product.id: 1}
