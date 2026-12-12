"""``createOrder`` documents what the endpoint does (#960): a guest may
place an order, from the cart its ``X-Cart-Id`` header names."""

from __future__ import annotations

from django.urls import reverse


def _operation(openapi_schema) -> dict:
    return openapi_schema["paths"][reverse("order-list")]["post"]


def test_create_order_declares_the_cart_id_header(openapi_schema):
    parameters = _operation(openapi_schema)["parameters"]

    header = next(p for p in parameters if p["name"] == "X-Cart-Id")
    assert header["in"] == "header"
    assert header["schema"] == {"type": "string", "format": "uuid"}
    assert not header.get("required", False)


def test_create_order_keeps_its_language_parameter(openapi_schema):
    parameters = _operation(openapi_schema)["parameters"]

    assert [p["name"] for p in parameters if p["in"] == "query"] == [
        "languageCode"
    ]


def test_create_order_is_open_to_guests_and_says_so(openapi_schema):
    operation = _operation(openapi_schema)

    assert {} in operation["security"]
    assert "X-Cart-Id" in operation["description"]
