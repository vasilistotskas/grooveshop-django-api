"""An account deleted in the store admin takes its cart with it.

The deletion's cascade removes the cart's lines before the cart, so it locks
the cart first (``Cart.lock_rows_of_accounts``), as every writer of its lines
does: else each waited for the other, and PostgreSQL ended one of them.
"""

from __future__ import annotations

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from cart.factories import CartItemFactory
from cart.models import Cart, CartItem
from cart.services import CartAttributionService
from notification.models import PushSubscription
from product.factories import ProductFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.concurrency import in_thread
from tests.utils.push import Browser
from user.factories import UserAccountFactory
from user.models import UserAccount

WAIT_SECONDS = 20

PAGES = ["delete", "delete_selected"]


def _staff() -> Client:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


def _delete_on(page: str, staff: Client, account: UserAccount):
    if page == "delete":
        address = reverse("admin:user_useraccount_delete", args=[account.pk])
        return staff.post(address, {"post": "yes"})
    return staff.post(
        reverse("admin:user_useraccount_changelist"),
        {"action": page, "_selected_action": [account.pk], "post": "yes"},
    )


def _line() -> CartItem:
    return CartItemFactory(
        cart=Cart.objects.create(user=UserAccountFactory(num_addresses=0)),
        product=ProductFactory(num_images=0, num_reviews=0, stock=10),
        quantity=1,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("page", PAGES)
def test_an_account_with_a_push_device_is_deleted_with_it(page):
    account = UserAccountFactory(num_addresses=0)
    Browser().register(account)

    response = _delete_on(page, _staff(), account)

    assert response.status_code == status.HTTP_302_FOUND
    assert not UserAccount.objects.filter(pk=account.pk).exists()
    assert not PushSubscription.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("page", PAGES)
def test_a_push_device_is_not_deleted_from_a_page_of_its_own(page):
    device = Browser().register(UserAccountFactory(num_addresses=0))
    staff = _staff()

    if page == "delete":
        response = staff.post(
            reverse(
                "admin:notification_pushsubscription_delete", args=[device.pk]
            ),
            {"post": "yes"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
    else:
        staff.post(
            reverse("admin:notification_pushsubscription_changelist"),
            {"action": page, "_selected_action": [device.pk], "post": "yes"},
        )

    assert PushSubscription.objects.filter(pk=device.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("page", PAGES)
def test_the_cart_is_locked_before_its_account_is_deleted(page):
    line = _line()
    account = line.cart.user
    staff = _staff()

    with CaptureQueriesContext(connection) as queries:
        response = _delete_on(page, staff, account)

    assert response.status_code == status.HTTP_302_FOUND
    assert not UserAccount.objects.filter(pk=account.pk).exists()
    lock, *deletes = [
        sql
        for sql in (query["sql"] for query in queries)
        if (" FOR UPDATE" in sql and 'FROM "cart_cart"' in sql)
        or sql.startswith(
            ('DELETE FROM "cart_cartitem"', 'DELETE FROM "cart_cart"')
        )
    ]
    assert 'WHERE "cart_cart"."user_id" IN' in lock, lock
    assert [sql.split(" WHERE ")[0] for sql in deletes] == [
        'DELETE FROM "cart_cartitem"',
        'DELETE FROM "cart_cart"',
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("page", PAGES)
def test_an_account_deleted_while_its_list_is_written(monkeypatch, page):
    """The deletion waits for the list, then takes the account and its cart."""
    line = _line()
    account = line.cart.user
    staff = _staff()
    deletions, failures, waited = [], [], []
    capture = CartAttributionService.capture

    # Called once the list holds the cart's lock, before it writes a line.
    def capture_once_the_deletion_came(*args, **kwargs):
        deletions.append(
            in_thread(
                lambda: _delete_on(page, staff, account),
                failures,
            )
        )
        waited.append(deletions[0].blocked_within(WAIT_SECONDS))
        return capture(*args, **kwargs)

    monkeypatch.setattr(
        CartAttributionService, "capture", capture_once_the_deletion_came
    )
    shopper = APIClient()
    shopper.force_authenticate(user=account)

    response = shopper.put(
        reverse("cart-item-list"),
        {"items": [{"product": line.product_id, "quantity": 3}]},
        format="json",
    )
    deletions[0].finish(timeout=WAIT_SECONDS)

    assert waited == [True]
    assert response.status_code in (
        status.HTTP_200_OK,
        status.HTTP_404_NOT_FOUND,
    )
    assert not failures, failures
    assert not UserAccount.objects.filter(pk=account.pk).exists()
    assert not Cart.objects.exists()
    assert not CartItem.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_an_account_that_joins_select_all_once_the_carts_are_locked_stays():
    """Its cart is not locked: it is left for the next selection."""
    account = _line().cart.user
    staff = _staff()
    joined: list[int] = []
    failures: list[BaseException] = []

    def join() -> None:
        joined.append(UserAccountFactory(num_addresses=0).pk)

    def join_once_the_carts_are_locked(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if 'FROM "cart_cart"' in sql and " FOR UPDATE" in sql and not joined:
            in_thread(join, failures).finish(timeout=WAIT_SECONDS)
        return result

    customers = reverse(
        "admin:user_useraccount_changelist", query={"is_superuser__exact": 0}
    )

    with connection.execute_wrapper(join_once_the_carts_are_locked):
        response = staff.post(
            customers,
            {
                "action": "delete_selected",
                "_selected_action": [account.pk],
                "select_across": "1",
                "post": "yes",
            },
        )

    assert response.status_code == status.HTTP_302_FOUND
    assert not failures, failures
    assert [
        *UserAccount.objects.filter(is_superuser=False).values_list(
            "pk", flat=True
        )
    ] == joined
