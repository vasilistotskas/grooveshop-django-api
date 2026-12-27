"""Writes to a cart while a merge joins it with another.

``CartService.merge_carts`` locks both cart rows, then their lines, and
deletes the one it merged. A write that took a line first deadlocked with
it (one of the two answered 500 and its products were lost or stayed), one
that took no cart lock changed a line the merge had already counted, and one
that came after it wrote to a cart that was gone. Every write takes the cart's row
first (``CartService.lock_cart``), so it comes before the whole merge or
after it, and after it goes to the cart the request still names or is
refused as ``cart_not_found``.

Every merge and request here runs on a connection of its own.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import timedelta

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIClient

from cart.factories import CartItemFactory
from cart.models import Cart, CartItem
from cart.services import CartService
from cart.tasks import cleanup_old_guest_carts
from cart.views.cart import CartViewSet
from cart.views.item import CartItemViewSet
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.item import OrderItem
from order.payments.service import PaymentSettlementService
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.concurrency import in_thread, race
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)

WAIT_SECONDS = 20


def _merge(guest_cart: Cart, own_cart: Cart) -> None:
    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    CartService(request=request).merge_carts(guest_cart, own_cart)


@pytest.fixture
def product():
    return ProductFactory(num_images=0, num_reviews=0, stock=10, active=True)


@pytest.fixture
def own_cart():
    return Cart.objects.create(user=UserAccountFactory(num_addresses=0))


@pytest.fixture
def guest_line(product):
    return CartItemFactory(
        cart=Cart.objects.create(user=None), product=product, quantity=2
    )


def _as_guest(cart: Cart) -> APIClient:
    return APIClient(
        raise_request_exception=False,
        headers={"X-Cart-Id": str(cart.uuid)},
    )


def _as_owner(cart: Cart) -> APIClient:
    client = APIClient(raise_request_exception=False)
    client.force_authenticate(cart.user)
    return client


def _units() -> dict[tuple[int, int], int]:
    return {
        (cart_id, product_id): quantity
        for cart_id, product_id, quantity in CartItem.objects.values_list(
            "cart_id", "product_id", "quantity"
        )
    }


@pytest.fixture
def once_resolved(monkeypatch) -> Callable[[Callable[[], None]], None]:
    """Run a call once a request has resolved its cart, before it writes."""

    def arrange(then: Callable[[], None]) -> None:
        for view in (CartViewSet, CartItemViewSet):

            def initial(self, *args, _real=view.initial, **kwargs):
                _real(self, *args, **kwargs)
                then()

            monkeypatch.setattr(view, "initial", initial)

    return arrange


@pytest.fixture
def during_a_merge(monkeypatch, once_resolved, guest_line, own_cart):
    """Answer *send* sent while the merge holds both carts and has counted
    their lines, but changed none: the request must wait for it."""

    def run(send: Callable[[], Response]) -> Response:
        counted, go_on = threading.Event(), threading.Event()
        merge_failures: list[BaseException] = []
        merges = []
        judged = CartService.orders_awaiting_on

        def paused(cart):
            counted.set()
            assert go_on.wait(WAIT_SECONDS), "the merge was never let go on"
            return judged(cart)

        monkeypatch.setattr(
            CartService, "orders_awaiting_on", staticmethod(paused)
        )

        writing = threading.Event()

        def start_the_merge():
            merges.append(
                in_thread(
                    lambda: _merge(guest_line.cart, own_cart), merge_failures
                )
            )
            assert counted.wait(WAIT_SECONDS), merge_failures
            writing.set()

        once_resolved(start_the_merge)
        answers: list[Response] = []
        failures: list[BaseException] = []
        request = in_thread(lambda: answers.append(send()), failures)
        assert writing.wait(WAIT_SECONDS), (failures, answers)
        waited = request.blocked_within(10)
        go_on.set()
        request.finish(timeout=60)
        merges[0].finish(timeout=60)

        assert not merge_failures, merge_failures
        assert not failures, failures
        assert waited, "the request did not wait for the merge"
        return answers[0]

    return run


@pytest.fixture
def after_the_merge(once_resolved, guest_line, own_cart):
    """Merge once the request has resolved its cart, before it writes."""

    def merge() -> None:
        failures: list[BaseException] = []
        in_thread(lambda: _merge(guest_line.cart, own_cart), failures).finish(
            timeout=30
        )
        assert not failures, failures

    once_resolved(merge)


def _assert_cart_not_found(response: Response) -> None:
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "cart_not_found"


def test_a_lowered_quantity_waits_for_the_merge_that_counted_it(
    during_a_merge, guest_line, own_cart, product
):
    """Lowered after the merge judged the guest's unpaid order by it, the
    line brought one unit fewer than the order was told it did, and the
    settlement took that one from the account's own."""
    CartItemFactory(cart=own_cart, product=product, quantity=1)
    order = OrderFactory(
        user=None,
        pay_way=PayWayFactory.create_online_payment("stripe"),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
        payment_id="pi_lowered",
        metadata={
            "cart_snapshot": {"cart_uuid": str(guest_line.cart.uuid)},
            "checkout_fingerprint": {"lines": {str(product.pk): 2}},
        },
    )
    OrderItem.objects.create(
        order=order,
        product=product,
        quantity=2,
        price=Money(10, "EUR"),
        sort_order=1,
    )

    response = during_a_merge(
        lambda: _as_guest(guest_line.cart).put(
            reverse("cart-item-detail", args=[guest_line.pk]),
            {"quantity": 1},
            format="json",
        )
    )

    _assert_cart_not_found(response)
    assert _units() == {(own_cart.pk, product.pk): 3}
    PaymentSettlementService.handle_payment_succeeded(
        "pi_lowered", captured=order.calculate_order_total_amount()
    )
    assert _units() == {(own_cart.pk, product.pk): 1}


def test_emptying_the_accounts_cart_waits_for_the_merge(
    during_a_merge, own_cart, product
):
    CartItemFactory(cart=own_cart, product=product, quantity=1)

    response = during_a_merge(
        lambda: _as_owner(own_cart).delete(reverse("cart-detail"))
    )

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert _units() == {}
    assert not Cart.objects.exists()


def test_emptying_a_cart_that_was_joined_is_not_reported_done(
    during_a_merge, guest_line, own_cart, product
):
    CartItemFactory(cart=own_cart, product=product, quantity=1)

    response = during_a_merge(
        lambda: _as_guest(guest_line.cart).delete(reverse("cart-detail"))
    )

    _assert_cart_not_found(response)
    assert _units() == {(own_cart.pk, product.pk): 3}


def test_an_add_waiting_for_a_merge_sees_the_last_place_taken(
    settings, during_a_merge, own_cart, product
):
    settings.CART_MAX_LINES = 1
    extra = ProductFactory(num_images=0, num_reviews=0, stock=10, active=True)
    response = during_a_merge(
        lambda: _as_owner(own_cart).post(
            reverse("cart-item-list"),
            {"product": extra.pk, "quantity": 1},
            format="json",
        )
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "cart_line_limit"
    assert _units() == {(own_cart.pk, product.pk): 2}


def test_two_adds_at_once_do_not_both_take_the_last_place(settings, own_cart):
    settings.CART_MAX_LINES = 1
    products = iter(
        ProductFactory.create_batch(
            2, num_images=0, num_reviews=0, stock=10, active=True
        )
    )

    def add() -> int:
        return (
            _as_owner(own_cart)
            .post(
                reverse("cart-item-list"),
                {"product": next(products).pk, "quantity": 1},
                format="json",
            )
            .status_code
        )

    answers, failures = race(add)

    assert failures == []
    assert sorted(answers) == [
        status.HTTP_201_CREATED,
        status.HTTP_400_BAD_REQUEST,
    ]
    assert own_cart.items.count() == 1


def test_an_add_waits_for_the_merge_that_brings_the_product(
    during_a_merge, own_cart, product
):
    response = during_a_merge(
        lambda: _as_owner(own_cart).post(
            reverse("cart-item-list"),
            {"product": product.pk, "quantity": 1},
            format="json",
        )
    )

    assert response.status_code == status.HTTP_201_CREATED
    assert response.json()["quantity"] == 3
    assert _units() == {(own_cart.pk, product.pk): 3}


@pytest.mark.usefixtures("after_the_merge")
@pytest.mark.parametrize("same_product", [True, False])
def test_an_add_to_a_cart_that_was_joined_is_refused(
    guest_line, own_cart, product, same_product
):
    added = (
        product
        if same_product
        else ProductFactory(num_images=0, num_reviews=0, stock=10, active=True)
    )

    response = _as_guest(guest_line.cart).post(
        reverse("cart-item-list"),
        {"product": added.pk, "quantity": 1},
        format="json",
    )

    _assert_cart_not_found(response)
    assert _units() == {(own_cart.pk, product.pk): 2}
    assert Cart.objects.count() == 1


class TestTheAccountsCartIsGone:
    """The account's own cart was ordered or emptied from another device
    once the request had resolved it. The request names the account, so it
    goes on with the cart the account has now."""

    @pytest.fixture(autouse=True)
    def _emptied_elsewhere(self, once_resolved, own_cart):
        once_resolved(lambda: Cart.objects.filter(pk=own_cart.pk).delete())

    def test_an_add_starts_the_accounts_next_cart(self, own_cart, product):
        CartItemFactory(cart=own_cart, product=product, quantity=2)

        response = _as_owner(own_cart).post(
            reverse("cart-item-list"),
            {"product": product.pk, "quantity": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        cart = Cart.objects.get(user=own_cart.user)
        assert response.json()["cartId"] == str(cart.uuid)
        assert _units() == {(cart.pk, product.pk): 1}

    def test_a_quantity_of_a_line_that_went_with_it_is_refused(
        self, own_cart, product
    ):
        line = CartItemFactory(cart=own_cart, product=product, quantity=2)

        response = _as_owner(own_cart).put(
            reverse("cart-item-detail", args=[line.pk]),
            {"quantity": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _units() == {}

    def test_emptying_it_again_is_done(self, own_cart, product):
        CartItemFactory(cart=own_cart, product=product, quantity=2)

        response = _as_owner(own_cart).delete(reverse("cart-detail"))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Cart.objects.exists()


def test_the_sweep_leaves_a_cart_its_guest_came_back_to(guest_line, product):
    """The sweep waits for the request that holds the cart, then judges the
    cart as that request left it."""
    cart = guest_line.cart
    Cart.objects.filter(pk=cart.pk).update(
        last_activity=timezone.now() - timedelta(days=400)
    )
    failures: list[BaseException] = []

    with transaction.atomic():
        Cart.objects.select_for_update().get(pk=cart.pk)
        cart.refresh_last_activity()
        sweep = in_thread(cleanup_old_guest_carts, failures)
        assert sweep.blocked_within(10), "the sweep did not wait"
    sweep.finish(timeout=30)

    assert not failures, failures
    assert _units() == {(cart.pk, product.pk): 2}


def test_a_write_that_names_a_line_follows_it_to_the_joined_cart(
    guest_line, own_cart
):
    """Staff's writes, and a removal: the line's cart is read before it can
    be locked, and the merge moves the line while the lock is waited for."""
    line = CartItem.objects.filter(pk=guest_line.pk)
    guest_cart = guest_line.cart
    failures: list[BaseException] = []

    def lock() -> None:
        with transaction.atomic():
            Cart.lock_carts_of(line)
            locked.set()
            assert done.wait(WAIT_SECONDS), "the test did not look"

    locked, done = threading.Event(), threading.Event()
    with transaction.atomic():
        _merge(guest_cart, own_cart)
        write = in_thread(lock, failures)
        assert write.blocked_within(WAIT_SECONDS), "it did not wait"
    try:
        assert locked.wait(WAIT_SECONDS), "it never had its locks"
        with transaction.atomic():
            free = Cart.objects.select_for_update(skip_locked=True).filter(
                pk=own_cart.pk
            )
            assert not free.exists()
    finally:
        done.set()
        write.finish(timeout=WAIT_SECONDS)

    assert not failures, failures
