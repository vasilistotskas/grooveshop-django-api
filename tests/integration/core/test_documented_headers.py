"""Headers a client acts on are in the OpenAPI document (#1227)."""

from __future__ import annotations


def _responses_with_retry_after(operation: dict) -> dict[str, dict]:
    return {
        code: response["headers"]["Retry-After"]
        for code, response in operation["responses"].items()
        if "Retry-After" in response.get("headers", {})
    }


def test_an_order_refused_for_a_payment_in_progress_says_when_to_retry(
    openapi_schema,
):
    operation = openapi_schema["paths"]["/api/v1/order"]["post"]

    (header,) = _responses_with_retry_after(operation).items()

    assert header[0] == "409"
    assert header[1]["schema"] == {"type": "integer"}
    # The code's other 409s carry none.
    assert not header[1].get("required", False)


def test_the_gift_card_check_takes_the_cart_it_is_checked_for(openapi_schema):
    operation = openapi_schema["paths"]["/api/v1/giftcard/check"]["post"]

    headers = {
        parameter["name"]: parameter
        for parameter in operation["parameters"]
        if parameter["in"] == "header"
    }

    assert set(headers) == {"X-Cart-Id", "X-Cart-Token"}
    assert headers["X-Cart-Id"]["schema"] == {
        "type": "string",
        "format": "uuid",
    }
    assert not any(header.get("required") for header in headers.values())
