"""A malformed secret header must be refused, never crash the request.

`secrets.compare_digest` raises `TypeError` when either `str` argument
holds a non-ASCII character, and Django decodes header bytes with
latin-1 — so any byte >= 0x80 reached the comparison as exactly such a
`str`. The endpoints that use it answer 404 to an anonymous caller
specifically so their existence is not advertised; a 500 on one
particular malformed token advertised it, and filled the error tracker
with what looked like a live incident.
"""

from __future__ import annotations

import pytest
from django.test import RequestFactory, override_settings

from cart.models import Cart
from core.api.throttling import _gateway_ident
from tenant.internal import (
    INTERNAL_CALLER,
    InternalTokenAuthentication,
    is_internal_caller,
)

HIGH_BYTE = "\xff"
CART_ID = "521b14f2-da94-48eb-9426-9cfa922606f8"


@override_settings(AGENT_GATEWAY_INTERNAL_SECRET="s3cret")
def test_internal_caller_refuses_a_non_ascii_token():
    assert is_internal_caller(HIGH_BYTE) is False


@override_settings(AGENT_GATEWAY_INTERNAL_SECRET="s3cret")
def test_internal_caller_still_accepts_the_real_secret():
    assert is_internal_caller("s3cret") is True
    assert is_internal_caller("wrong") is False


@override_settings(AGENT_GATEWAY_INTERNAL_SECRET="s3cret")
@pytest.mark.parametrize("token", [HIGH_BYTE, "wrong", ""])
def test_the_authentication_refuses_without_raising(token):
    request = RequestFactory().get("/", HTTP_X_INTERNAL_TOKEN=token)
    assert InternalTokenAuthentication().authenticate(request) is None


@override_settings(AGENT_GATEWAY_INTERNAL_SECRET="s3cret")
def test_the_authentication_accepts_the_real_secret():
    request = RequestFactory().get("/", HTTP_X_INTERNAL_TOKEN="s3cret")
    user, auth = InternalTokenAuthentication().authenticate(request)
    assert user.is_anonymous
    assert auth == INTERNAL_CALLER


@override_settings(AGENT_GATEWAY_INTERNAL_SECRET="s3cret")
def test_throttle_bypass_refuses_a_non_ascii_header():
    request = RequestFactory().get(
        "/",
        HTTP_X_INTERNAL_GATEWAY=HIGH_BYTE,
        HTTP_X_CART_ID=CART_ID,
    )
    assert _gateway_ident(request) is None


@override_settings(AGENT_GATEWAY_INTERNAL_SECRET="s3cret")
@pytest.mark.django_db
def test_throttle_bypass_still_works_for_the_real_secret():
    cart = Cart.objects.create(user=None)
    request = RequestFactory().get(
        "/",
        HTTP_X_INTERNAL_GATEWAY="s3cret",
        HTTP_X_CART_ID=str(cart.uuid),
    )
    assert _gateway_ident(request) == str(cart.uuid)


@override_settings(AGENT_GATEWAY_INTERNAL_SECRET="s3cret")
@pytest.mark.django_db
@pytest.mark.parametrize("cart_id", ["abc", CART_ID])
def test_a_cart_id_that_names_no_cart_is_not_an_identity(cart_id):
    request = RequestFactory().get(
        "/",
        HTTP_X_INTERNAL_GATEWAY="s3cret",
        HTTP_X_CART_ID=cart_id,
    )
    assert _gateway_ident(request) is None
