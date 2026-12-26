from __future__ import annotations

import pytest
from django.test import Client
from django.utils import translation

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from user.factories import UserAccountFactory


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture
def client():
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client
