"""A personal code ends with the account it was given to, however the account
goes."""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from extra_settings.models import Setting
from rest_framework import status
from rest_framework.test import APIClient

from cart.factories import CartFactory, CartItemFactory
from order.factories import OrderFactory
from product.factories.product import ProductFactory
from promotion.factories import PromotionCodeFactory, PromotionFactory
from promotion.models import PromotionCode, PromotionRedemption
from user.factories.account import UserAccountFactory

User = get_user_model()
pytestmark = pytest.mark.django_db

PASSWORD = "S3cure-pass-phrase!"


@pytest.fixture(autouse=True)
def promotions_on():
    original = Setting.get.__func__

    def _get(cls, key, default=None):
        if key == "PROMOTIONS_ENABLED":
            return True
        return original(cls, key, default)

    with patch.object(Setting, "get", classmethod(_get)):
        yield


def _customer():
    """A customer with a password and a verified address."""
    account = UserAccountFactory(plain_password=PASSWORD, num_addresses=0)
    EmailAddress.objects.create(
        user=account, email=account.email, verified=True, primary=True
    )
    return account


def _code(**fields):
    """A code of an offer that is otherwise public."""
    return PromotionCodeFactory(
        promotion=PromotionFactory(benefit_value=Decimal(10)), **fields
    )


def _erase(account, capture) -> None:
    """The customer deletes their account, as the storefront asks it."""

    def allauth(path, body, **headers):
        response = Client().post(
            f"/_allauth/app/v1{path}",
            data=json.dumps(body),
            content_type="application/json",
            **headers,
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response

    login = allauth(
        "/auth/login", {"email": account.email, "password": PASSWORD}
    )
    token = login.json()["meta"]["session_token"]
    allauth(
        "/auth/reauthenticate",
        {"password": PASSWORD},
        HTTP_X_SESSION_TOKEN=token,
    )
    client = APIClient()
    client.force_authenticate(user=account)
    with capture(execute=True):
        response = client.post(
            reverse("user-account-delete-account", args=[account.pk]),
            {"confirmation": "DELETE"},
            format="json",
            HTTP_X_SESSION_TOKEN=token,
        )
    assert response.status_code == status.HTTP_202_ACCEPTED
    assert not User.objects.filter(pk=account.pk).exists()


def _admin_client() -> Client:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True, num_addresses=0),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def _admin_delete(account, capture) -> None:
    response = _admin_client().post(
        reverse("admin:user_useraccount_delete", args=[account.pk]),
        {"post": "yes"},
    )
    assert response.status_code == status.HTTP_302_FOUND
    assert not User.objects.filter(pk=account.pk).exists()


def _admin_bulk_delete(account, capture) -> None:
    response = _admin_client().post(
        reverse("admin:user_useraccount_changelist"),
        {
            "action": "delete_selected",
            "_selected_action": [account.pk],
            "post": "yes",
        },
    )
    assert response.status_code == status.HTTP_302_FOUND
    assert not User.objects.filter(pk=account.pk).exists()


def _queryset_delete(account, capture) -> None:
    User.objects.filter(pk=account.pk).delete()


def _delete(account, capture) -> None:
    account.delete()


PATHS = [_erase, _admin_delete, _admin_bulk_delete, _queryset_delete, _delete]


def _assert_nobody_redeems(code: PromotionCode) -> None:
    cart = CartFactory(user=None, num_cart_items=0)
    CartItemFactory(
        cart=cart,
        product=ProductFactory(active=True, stock=10, num_images=0),
        quantity=1,
    )
    applied = APIClient().post(
        reverse("cart-coupon"),
        {"code": code.code},
        format="json",
        headers={"X-Cart-Id": str(cart.uuid)},
    )
    assert applied.status_code == status.HTTP_400_BAD_REQUEST, applied.content
    assert applied.data["reason"] == "discount_code_invalid"
    offers = APIClient().get(reverse("promotion:promotion-public-list"))
    assert offers.status_code == status.HTTP_200_OK
    assert code.code not in json.dumps(offers.json())


@pytest.mark.parametrize("delete", PATHS, ids=lambda path: path.__name__)
def test_nobody_redeems_the_code_of_a_deleted_account(
    delete, django_capture_on_commit_callbacks
):
    account = _customer()
    code = _code(assigned_to=account)
    redemption = PromotionRedemption.objects.create(
        promotion=code.promotion,
        code=code,
        order=OrderFactory(user=account, num_order_items=0),
        user=account,
        amount=Decimal("1.00"),
    )

    delete(account, django_capture_on_commit_callbacks)

    _assert_nobody_redeems(code)
    code.refresh_from_db()
    assert (code.is_active, code.assigned_to_id) == (False, None)
    # The row stays for the order that used it.
    redemption.refresh_from_db()
    assert redemption.code_id == code.pk


def test_erasure_ends_a_code_bound_to_the_accounts_address_alone(
    django_capture_on_commit_callbacks,
):
    account = _customer()
    code = _code(assigned_to_email=account.email.upper())

    _erase(account, django_capture_on_commit_callbacks)

    _assert_nobody_redeems(code)
    code.refresh_from_db()
    assert (code.is_active, code.assigned_to_email) == (False, "")


def test_the_codes_of_others_and_of_nobody_stay(
    django_capture_on_commit_callbacks,
):
    account = _customer()
    other = UserAccountFactory(num_addresses=0)
    theirs = _code(assigned_to=other)
    their_address = _code(assigned_to_email="someone@example.test")
    public = _code()

    _erase(account, django_capture_on_commit_callbacks)

    for code, expected in (
        (theirs, (True, other.pk, "")),
        (their_address, (True, None, "someone@example.test")),
        (public, (True, None, "")),
    ):
        code.refresh_from_db()
        assert (
            code.is_active,
            code.assigned_to_id,
            code.assigned_to_email,
        ) == expected
