from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from google_ads_dm import client
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory

CUSTOMER_ID = "1234567890"
MANAGER_ID = "0987654321"
ACTION_ID = "987654321"
ACCESS_TOKEN = "ya29.a0-not-a-real-access-token"
PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----not-a-real-key"
KEY_JSON = (
    '{"type": "service_account", "client_email": "dm@project.iam", '
    f'"private_key": "{PRIVATE_KEY}"}}'
)
GCLID = "Cj0KCQiA-click_id-123"
EMAIL = "Maria@Example.com"
PHONE = "+306912345678"
#: 2025-12-14T16:33:20+00:00
PAID_AT_MICROS = 1_765_730_000_000_000


def set_switch(enabled: bool) -> None:
    Setting.objects.update_or_create(
        name="GOOGLE_ADS_SERVER_PURCHASES_ENABLED",
        defaults={"value": enabled, "value_type": "bool"},
    )


def store_stand_in(**overrides):
    return SimpleNamespace(
        **{
            "schema_name": "test-google-ads-tenant",
            "google_ads_customer_id": CUSTOMER_ID,
            "google_ads_login_customer_id": "",
            "google_ads_purchase_conversion_action_id": ACTION_ID,
            "is_suspended": False,
            **overrides,
        }
    )


def micros_ago(**delta) -> int:
    return int((timezone.now() - timedelta(**delta)).timestamp() * 1_000_000)


def ads_context(**overrides):
    """The ``google_ads`` object the checkout stores on ``order.metadata``."""
    return {
        "gclid": GCLID,
        "ad_user_data": True,
        "ad_personalization": False,
        **overrides,
    }


def ads_order(*, metadata=None, **fields):
    """A paid order due 49.90 EUR."""
    return OrderFactory(
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        amount_due=Money("49.90", "EUR"),
        email=fields.pop("email", EMAIL),
        phone=fields.pop("phone", PHONE),
        metadata=(
            {"google_ads": ads_context()} if metadata is None else metadata
        ),
        **fields,
    )


class FakeCredentials:
    """``service_account.Credentials`` without Google: invalid until its
    first refresh, which sets the token."""

    def __init__(self) -> None:
        self.token: str | None = None
        self.valid = False
        self.refresh = Mock(side_effect=self._refresh)

    def _refresh(self, request) -> None:
        self.token = ACCESS_TOKEN
        self.valid = True


@pytest.fixture
def credentials(settings):
    """The platform's key is set and ``google.auth`` is a fake."""
    settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = KEY_JSON
    fake = FakeCredentials()
    client._credentials.cache_clear()
    with patch(
        "google_ads_dm.client.service_account.Credentials"
        ".from_service_account_info",
        return_value=fake,
    ) as build:
        fake.build = build
        yield fake
    client._credentials.cache_clear()


@pytest.fixture
def ads_store(bind_tenant, db, credentials):
    """A store with its ids, the switch on and the platform's key set."""
    bind_tenant(store_stand_in())
    set_switch(True)


def answer(status: int, body: dict | None = None) -> Mock:
    """A ``requests.Response`` stand-in: *status* and, when *body* is given,
    its JSON (no body is what a proxy's HTML page looks like)."""
    response = Mock(status_code=status)
    if body is None:
        response.json.side_effect = ValueError("not JSON")
    else:
        response.json.return_value = body
    return response


def google_error(code: int, status: str, *details: dict) -> dict:
    """The body Google's REST errors carry (``error.code``, ``.status``,
    ``.details``)."""
    return {
        "error": {
            "code": code,
            "message": "Google's message.",
            "status": status,
            "details": list(details),
        }
    }


def quota_info(quota_limit: str) -> dict:
    """The ``ErrorInfo`` detail of a RESOURCE_EXHAUSTED answer."""
    return {
        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
        "reason": "RATE_LIMIT_EXCEEDED",
        "metadata": {"quota_limit": quota_limit, "quota_location": "global"},
    }


@pytest.fixture
def post():
    """``requests.post`` as the client calls it, answering 200."""
    with patch("google_ads_dm.client.requests.post") as mock:
        mock.return_value = answer(200, {})
        yield mock
