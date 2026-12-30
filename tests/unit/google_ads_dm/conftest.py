from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting
from google.auth import credentials as google_credentials
from google.auth._helpers import utcnow

from google_ads_dm import client
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from tests.utils.google_ads import (
    SERVICE_ACCOUNT_EMAIL,
    write_credential_configuration,
)

CUSTOMER_ID = "1234567890"
MANAGER_ID = "0987654321"
ACTION_ID = "987654321"
ACCESS_TOKEN = "ya29.a0-not-a-real-access-token"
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


@pytest.fixture
def configuration_file(tmp_path, settings):
    """A writer of the platform's credential configuration file, at the
    path the setting names: ``write()`` writes the real configuration,
    ``write(text)`` writes *text*; each returns the path. The projected
    token is a file beside it, as the pod mounts it."""
    path = write_credential_configuration(tmp_path)
    settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = path
    real = Path(path).read_text(encoding="utf-8")
    client._credentials.cache_clear()
    client._session.cache_clear()

    def write(text: str | None = None) -> str:
        Path(path).write_text(real if text is None else text, encoding="utf-8")
        return path

    yield write
    client._credentials.cache_clear()
    client._session.cache_clear()


class FakeCredentials(google_credentials.Credentials):
    """``identity_pool.Credentials`` without Google: no token until its
    first refresh. ``google.auth``'s own ``before_request`` and
    ``AuthorizedSession`` run for real on top of it, so what reaches
    ``requests`` is what production sends."""

    service_account_email = SERVICE_ACCOUNT_EMAIL
    #: What stood in for ``from_info`` (the ``credentials`` fixture).
    build: Mock

    def __init__(self) -> None:
        super().__init__()
        self.refresh_attempts = Mock(side_effect=self._issue_token)

    def refresh(self, request) -> None:
        self.refresh_attempts(request)

    def _issue_token(self, request) -> None:
        self.token = ACCESS_TOKEN
        self.expiry = None

    def expire(self) -> None:
        """The token's lifetime is over: it still exists, but is not valid."""
        self.expiry = utcnow() - timedelta(hours=1)


@pytest.fixture
def credentials(configuration_file):
    """The platform's credential configuration is set and
    ``google.auth``'s credentials are a fake."""
    configuration_file()
    fake = FakeCredentials()
    with patch(
        "google_ads_dm.client.identity_pool.Credentials.from_info",
        return_value=fake,
    ) as build:
        fake.build = build
        yield fake


@pytest.fixture
def ads_store(bind_tenant, db, credentials):
    """A store with its ids, the switch on and the platform's credential
    configuration set."""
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
    """The HTTP call under ``AuthorizedSession`` (``requests.Session``'s
    ``request``, called as ``(method, url, data=, headers=, timeout=,
    json=)``), answering 200."""
    with patch.object(requests.Session, "request") as mock:
        mock.return_value = answer(200, {})
        yield mock
