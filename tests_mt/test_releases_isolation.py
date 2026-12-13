"""Multi-tenant tests for ``releases``: pre-tenant sync and public-schema reads."""

from __future__ import annotations

import json

import pytest
from django.test import Client, RequestFactory, override_settings
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)

from releases.enum import Audience, Environment
from releases.models import WhatsNewEntry
from releases.sync import INTERNAL_RELEASES_SYNC_PATH
from releases.visibility import visible_entries
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from user.factories.account import UserAccountFactory


@pytest.mark.django_db
@override_settings(RELEASES_SYNC_SECRET="mt-sync-secret")
def test_sync_served_before_tenant_resolution_and_readable_from_store_schema(
    mt_tenant,
):
    payload = {
        "environment": "production",
        "services": {"backend": {"tag": "v3.298.0", "notes": "MT test"}},
        "entries": [
            {
                "id": "backend/mt-check",
                "release": "backend",
                "kind": "new",
                "area": "sales",
                "audience": "staff",
                "feature": None,
                "guide": "/admin/sales/orders",
                "el": {"title": "Δοκιμή", "body": "Σώμα δοκιμής."},
                "en": {"title": "Test", "body": "Test body."},
            }
        ],
    }

    # Dial an unresolvable cluster-internal Host through the real middleware
    # stack (including PlatformTenantMainMiddleware).
    client = Client()
    response = client.put(
        INTERNAL_RELEASES_SYNC_PATH,
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_HOST="backend-service",
        HTTP_X_INTERNAL_TOKEN="mt-sync-secret",
    )
    assert response.status_code == 204

    with schema_context(get_public_schema_name()):
        staff_user = UserAccountFactory(
            is_active=True, is_staff=True, is_superuser=False
        )
        UserTenantMembership.objects.create(
            user=staff_user,
            tenant=mt_tenant,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )
        setattr(staff_user, PLATFORM_IDENTITY_ATTR, True)
        assert staff_user.whats_new_seen_at is not None

    # Inside the store schema, public-schema entries are readable and filtered
    # by the store membership.
    with tenant_context(mt_tenant):
        request = RequestFactory().get("/admin/")
        request.user = staff_user
        with override_settings(SYSTEM_ENV="production"):
            entries = list(visible_entries(request))
        assert len(entries) == 1
        assert entries[0].entry_id == "backend/mt-check"
        assert entries[0].environment == Environment.PRODUCTION
        assert entries[0].audience == Audience.STAFF
        assert WhatsNewEntry.objects.filter(
            entry_id="backend/mt-check"
        ).exists()
