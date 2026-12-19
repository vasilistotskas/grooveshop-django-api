"""Fixtures of the store-inbox tests: the settings every one runs with and
the store's owner."""

from __future__ import annotations

import pytest
from django.core import mail
from django.core.cache import cache
from django.utils import translation

from tenant.enum import TenantMembershipRole
from tests.utils.staff import store_staff
from tests.utils.store_inboxes import OWNER_ACCOUNT, PLATFORM_OPERATOR


@pytest.fixture(autouse=True)
def _fresh(settings):
    cache.clear()
    settings.ADMINS = [PLATFORM_OPERATOR]
    settings.EMAIL_TRANSPORT = "smtp"
    settings.EMAIL_INBOX_NOTICE_INTERVAL_HOURS = 24
    settings.EMAIL_TEST_SENDS_PER_HOUR = 10
    mail.outbox.clear()
    with translation.override("en"):
        yield


@pytest.fixture
def owner(tenant):
    return store_staff(
        tenant, role=TenantMembershipRole.OWNER, email=OWNER_ACCOUNT
    )
