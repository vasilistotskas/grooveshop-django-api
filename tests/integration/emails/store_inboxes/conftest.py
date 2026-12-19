"""Fixtures of the store-inbox tests: the settings every one runs with,
the store's owner, and Resend mocked at ``requests`` for the lift."""

from __future__ import annotations

from unittest import mock

import pytest
from django.core import mail
from django.core.cache import cache
from django.utils import translation

from tenant.enum import TenantMembershipRole
from tests.utils.staff import store_staff
from tests.utils.store_inboxes import (
    OWNER_ACCOUNT,
    PLATFORM_KEY,
    RESEND_ID,
    resend_answer,
)


@pytest.fixture(autouse=True)
def _fresh(settings):
    cache.clear()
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


@pytest.fixture
def held_elsewhere():
    """Whether another schema on the platform's team suppresses the address.
    This suite has one physical schema, where every "other" schema reads
    the row being lifted, so the answer is set here; ``tests_mt`` proves
    the rule on real schemas."""
    with mock.patch(
        "emails.lift.held_elsewhere", return_value=False
    ) as patched:
        yield patched


@pytest.fixture
def resend(settings, held_elsewhere):
    settings.EMAIL_TRANSPORT = "resend"
    settings.RESEND_API_KEY = PLATFORM_KEY
    with (
        mock.patch(
            "emails.resend.requests.delete",
            return_value=resend_answer(
                200,
                {"object": "suppression", "id": "s_1", "deleted": True},
            ),
        ) as delete,
        mock.patch(
            "emails.resend.requests.post",
            return_value=resend_answer(200, {"id": RESEND_ID}),
        ) as post,
    ):
        yield delete, post
