from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from order.accounting.taxation import ChargeKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.models.vat_line import OrderVatLine
from product.factories.product import ProductFactory

MEASUREMENT_ID = "G-ABC123DEF4"
API_SECRET = "s3cr3t-api-secret"
CLIENT_ID = "1234567890.1234567890"
SESSION_ID = "1765730000"


def set_switch(enabled: bool) -> None:
    Setting.objects.update_or_create(
        name="GA4_MEASUREMENT_PROTOCOL_ENABLED",
        defaults={"value": enabled, "value_type": "bool"},
    )


def store_stand_in(**overrides):
    return SimpleNamespace(
        **{
            "schema_name": "test-ga4-tenant",
            "ga_tracking_id": MEASUREMENT_ID,
            "ga4_api_secret": API_SECRET,
            "is_suspended": False,
            **overrides,
        }
    )


def micros_ago(**delta) -> int:
    return int((timezone.now() - timedelta(**delta)).timestamp() * 1_000_000)


def ga4_context(**overrides):
    """The ``ga4`` object the checkout stores on ``order.metadata``."""
    return {
        "client_id": CLIENT_ID,
        "session_id": SESSION_ID,
        "ad_user_data": True,
        "ad_personalization": False,
        **overrides,
    }


def ga4_order(*, metadata=None, **fields):
    """A paid order with known figures: one line of two units at 22.70 (VAT
    24%), 4.50 shipping, 49.90 due. ``fields`` go to the factory (the
    ``pay_way`` it is placed under, for one)."""
    order = OrderFactory(
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        amount_due=Money("49.90", "EUR"),
        shipping_price=Money("4.50", "EUR"),
        metadata={"ga4": ga4_context()} if metadata is None else metadata,
        **fields,
    )
    item = OrderItemFactory(
        order=order,
        product=ProductFactory(),
        price=Money("22.70", "EUR"),
        quantity=2,
        vat_rate=Decimal("24.0"),
        product_name="Extra virgin olive oil",
    )
    OrderVatLine.objects.create(
        order=order,
        item=item,
        kind=ChargeKind.GOODS,
        vat_rate=Decimal("24.0"),
        net=Decimal("36.61"),
        vat=Decimal("8.79"),
    )
    OrderVatLine.objects.create(
        order=order,
        kind=ChargeKind.SHIPPING,
        vat_rate=Decimal("24.0"),
        net=Decimal("3.63"),
        vat=Decimal("0.87"),
    )
    return order


@pytest.fixture
def ga4_store(bind_tenant, db):
    """A store with a ``G-`` id and an API secret and the switch on."""
    bind_tenant(store_stand_in())
    set_switch(True)


@pytest.fixture
def post():
    """``requests.post`` as the client calls it, answering 204."""
    with patch("ga4_mp.client.requests.post") as mock:
        mock.return_value = Mock(status_code=204)
        yield mock
