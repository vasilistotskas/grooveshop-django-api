"""Integration tests for ``GET /api/v1/whats-new/summary``."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone, translation
from rest_framework import status
from rest_framework.test import APIClient

from builder import staff_session
from releases.enum import Audience, Environment
from releases.factories import WhatsNewEntryFactory
from tenant.enum import TenantMembershipRole
from tenant.models import PlatformStaffToken, TenantDomain
from tests.utils.openapi import assert_matches_response
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory
from user.models import UserAccount

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant():
    tenant = store_tenant("whats_new_summary")
    TenantDomain.objects.create(
        tenant=tenant, domain="shop.example", is_primary=True
    )
    TenantDomain.objects.create(
        tenant=tenant, domain="api.shop.example", is_primary=False
    )
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


def _staff_bearer_client(token: str) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"StaffBearer {token}")
    return client


class TestWhatsNewSummary:
    def test_returns_unread_count_and_absolute_url_for_builder_session(
        self, tenant, openapi_schema
    ):
        now = timezone.now()
        staff = store_staff(tenant, role=TenantMembershipRole.STAFF)
        UserAccount.objects.filter(pk=staff.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        # Visible & unread (1)
        WhatsNewEntryFactory(
            environment=Environment.PRODUCTION,
            entry_id="backend/summary-staff",
            audience=Audience.STAFF,
            published_at=now - timedelta(minutes=10),
        )
        # Older than watermark -> read
        WhatsNewEntryFactory(
            environment=Environment.PRODUCTION,
            entry_id="backend/summary-old",
            audience=Audience.STAFF,
            published_at=now - timedelta(hours=2),
        )
        # Higher audience -> hidden by visible_entries
        WhatsNewEntryFactory(
            environment=Environment.PRODUCTION,
            entry_id="backend/summary-admin",
            audience=Audience.ADMIN,
            published_at=now - timedelta(minutes=5),
        )

        # Open a real builder session token (StaffTokenScope.BUILDER).
        ticket = staff_session.mint_ticket(staff)
        session = staff_session.open_session(ticket)
        client = _staff_bearer_client(session.token)

        with translation.override("el"):
            response = client.get(
                reverse("whats-new-summary"),
                HTTP_HOST="api.shop.example",
            )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body == {
            "unread": 1,
            "url": "https://api.shop.example/admin/whats-new/",
        }
        assert_matches_response(
            openapi_schema, "/api/v1/whats-new/summary", body
        )

    def test_works_with_api_staff_token_and_english_locale(self, tenant):
        now = timezone.now()
        admin = store_staff(tenant, role=TenantMembershipRole.ADMIN)
        UserAccount.objects.filter(pk=admin.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        WhatsNewEntryFactory(
            environment=Environment.PRODUCTION,
            entry_id="backend/summary-admin-visible",
            audience=Audience.ADMIN,
            published_at=now - timedelta(minutes=5),
        )
        _, raw_token = PlatformStaffToken.objects.create(admin)

        with translation.override("en"):
            response = _staff_bearer_client(raw_token).get(
                reverse("whats-new-summary"),
                HTTP_HOST="api.shop.example",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "unread": 1,
            "url": "https://api.shop.example/en/admin/whats-new/",
        }

    def test_forwarded_storefront_host_returns_store_api_host_url(self, tenant):
        staff = store_staff(tenant, role=TenantMembershipRole.STAFF)
        ticket = staff_session.mint_ticket(staff)
        session = staff_session.open_session(ticket)
        client = _staff_bearer_client(session.token)

        with (
            override_settings(USE_X_FORWARDED_HOST=True),
            translation.override("el"),
        ):
            response = client.get(
                reverse("whats-new-summary"),
                HTTP_HOST="shop.example",
                HTTP_X_FORWARDED_HOST="shop.example",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "unread": 0,
            "url": "https://api.shop.example/admin/whats-new/",
        }

    def test_refuses_anonymous_caller(self, tenant):
        response = APIClient().get(reverse("whats-new-summary"))
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_refuses_non_staff_customer(self, tenant):
        customer = UserAccountFactory(is_active=True, is_staff=False)
        client = APIClient()
        client.force_authenticate(user=customer)

        response = client.get(reverse("whats-new-summary"))
        assert response.status_code == status.HTTP_403_FORBIDDEN
