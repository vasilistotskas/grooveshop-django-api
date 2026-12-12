"""``checkout_error_response``: the answer of ``POST /order`` to a refused
checkout, and the errors it leaves to the caller (#983)."""

from __future__ import annotations

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError

from order.exceptions import (
    CartNotReadyError,
    InsufficientStockError,
    InvalidOrderDataError,
    ProductNotFoundError,
)
from order.views.order.create_errors import checkout_error_response
from shipping.api_errors import PickupPointCheckUnavailable
from shipping.exceptions import PickupPointCheckUnavailableError


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("cart table unreadable"),
        ValidationError({"city": ["Required."]}),
        RedisConnectionError("cache down"),
    ],
    ids=["unknown", "validation", "redis"],
)
def test_an_error_the_endpoint_does_not_answer_is_left_to_the_caller(error):
    assert checkout_error_response(error) is None


def test_a_refused_permission_is_a_403_with_its_code():
    response = checkout_error_response(PermissionDenied())

    assert response is not None
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == "permission_denied"


def test_a_shortfall_is_a_400_naming_the_product():
    response = checkout_error_response(
        InsufficientStockError(product_id=7, available=1, requested=3)
    )

    assert response is not None
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == "insufficient_stock"
    assert response.data["error"] == {
        "type": "insufficient_stock",
        "product_id": 7,
        "available": 1,
        "requested": 3,
    }


def test_a_cart_not_ready_is_answered_before_its_parent_invalid_order_data():
    response = checkout_error_response(
        CartNotReadyError(["Out of stock"], insufficient_stock=False)
    )

    assert response is not None
    assert response.data["code"] == "cart_invalid"
    assert response.data["cart"] == ["Out of stock"]
    parent = checkout_error_response(InvalidOrderDataError("rows differ"))
    assert parent is not None
    assert parent.data["code"] == "invalid_order_data"


def test_a_deleted_product_is_a_cart_invalid_400():
    response = checkout_error_response(ProductNotFoundError(product_id=7))

    assert response is not None
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["error"] == {"type": "cart_invalid"}


def test_an_unchecked_pickup_point_raises_its_503_from_the_error():
    error = PickupPointCheckUnavailableError()

    with pytest.raises(PickupPointCheckUnavailable) as raised:
        checkout_error_response(error)

    assert raised.value.__cause__ is error
