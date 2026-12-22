"""Refunding order lines. Only the boundaries are faked: AADE (``FakeAade``),
Stripe (``FakeStripeRefunds``) and Viva (``FakeVivaApi``).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite

from order.admin.order import OrderAdmin
from order.models import (
    Order,
)
from user.factories import UserAccountFactory


@pytest.fixture(autouse=True)
def _render_and_site(settings):
    settings.SITE_NAME = "GrooveShop"
    settings.INFO_EMAIL = "support@example.com"
    settings.NUXT_BASE_URL = "http://example.com"
    settings.STATIC_BASE_URL = "http://example.com"
    settings.DEFAULT_FROM_EMAIL = "no-reply@example.com"
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-1.4 test",
    ):
        yield


@pytest.fixture
def staff():
    return UserAccountFactory(is_staff=True, is_superuser=True)


@pytest.fixture
def order_admin():
    return OrderAdmin(Order, AdminSite())
