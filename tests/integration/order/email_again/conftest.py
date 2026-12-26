from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import translation

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.integration.order.email_again.support import STAFF
from user.factories import UserAccountFactory


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture(autouse=True)
def _pdf():
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-rendered",
    ) as render:
        yield render


@pytest.fixture
def client(db):
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True, email=STAFF),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    return client
