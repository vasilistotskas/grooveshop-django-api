"""A BOX NOW locker order as a client places it, for the pickup-point tests.

``locker_checkout`` (``tests/integration/order/conftest.py``) builds the
cart, the rate, the locker and the pay way; these send the order for it.
"""

from __future__ import annotations

from django.urls import reverse
from extra_settings.models import Setting

from order.serializers.order_create import OrderCreateFromCartSerializer
from tests.utils.checkout import UNQUOTED, UNQUOTED_DIGEST, quoted_body
from tests.utils.legal import shown_legal_documents

BUYER = {
    "first_name": "Eleni",
    "last_name": "Georgiou",
    "email": "eleni@example.com",
    "phone": "+306900000002",
}
HOME = {
    "street": "Akadimias",
    "street_number": "3",
    "city": "Athens",
    "zipcode": "10671",
}


def locker_order_body(checkout, **body) -> dict:
    """The locker order a client sends, at the total its quote gave."""
    return quoted_body(
        checkout.client,
        {
            **BUYER,
            "country_id": checkout.country.alpha_2,
            "pay_way_id": checkout.pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
            "shipping_kind": "pickup_point",
            "shipping_provider_code": "boxnow",
            "boxnow_locker_id": "4",
            **body,
        },
        HTTP_X_CART_ID=str(checkout.cart.uuid),
    )


def post_locker_order(checkout, **body):
    """Quote the locker order, then place it at the quote's total, as a
    client does."""
    return checkout.client.post(
        reverse("order-list"),
        locker_order_body(checkout, **body),
        format="json",
        HTTP_X_CART_ID=str(checkout.cart.uuid),
    )


def default_compartment_size(size: int) -> None:
    """The store's size for a cart whose products carry no dimensions."""

    Setting.objects.update_or_create(
        name="BOXNOW_DEFAULT_COMPARTMENT_SIZE",
        defaults={"value_type": "int", "value_int": size},
    )


def order_serializer(**body) -> OrderCreateFromCartSerializer:
    """An order request's serializer for *country*, with the buyer and no
    quote, to judge the shape of a pickup or home order alone."""
    country = body.pop("country")
    return OrderCreateFromCartSerializer(
        data={
            **BUYER,
            "country_id": country.alpha_2,
            "pay_way_id": 1,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
            # The serializer checks the shape alone; no quote is compared.
            "expected_total": UNQUOTED,
            "expected_cart_digest": UNQUOTED_DIGEST,
            **body,
        }
    )
