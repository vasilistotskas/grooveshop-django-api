"""Credits are issued from the allocation stored when the money was claimed
(``order.accounting.credit_allocation``).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.stripe_refunds import FakeStripeRefunds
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
def stripe_refunds():
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as fake,
    ):
        yield fake


@pytest.fixture
def staff():
    return UserAccountFactory(is_staff=True, is_superuser=True)
