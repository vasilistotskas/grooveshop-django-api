"""A platform PATCH of a store must not undo a suspension that committed
while it was running.

Regression for #967: ``TenantAdminViewSet.update`` read the row without a
lock and saved the whole row, so an operator's edit that overlapped
``suspend_tenant`` wrote back ``is_active=True`` and an empty suspension.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from tenant.enum import SuspendedReason
from tenant.lifecycle import suspend_tenant
from tenant.models import Tenant
from tenant.serializers import TenantAdminSerializer
from tests.utils.concurrency import Worker, in_thread
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory

WAIT = 10

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.urls("tenant.urls_public"),
]


def test_a_store_patch_waits_for_a_concurrent_suspension_and_keeps_it():
    tenant = store_tenant("race_patch", is_active=True)
    errors: list[BaseException] = []
    blocked = False
    writer: Worker | None = None

    def suspend_concurrently() -> None:
        suspend_tenant(
            Tenant.objects.get(pk=tenant.pk), reason=SuspendedReason.MANUAL
        )

    original_update = TenantAdminSerializer.update

    def update_with_concurrent_suspension(self, instance, validated_data):
        nonlocal blocked, writer
        writer = in_thread(suspend_concurrently, errors)
        blocked = writer.blocked_within(WAIT)
        return original_update(self, instance, validated_data)

    client = APIClient()
    client.force_authenticate(
        user=UserAccountFactory(is_staff=True, is_superuser=True)
    )
    url = reverse("tenant-admin-detail", args=[tenant.pk])

    with (
        patch(
            "tenant.auth_backends.is_platform_staff_session",
            return_value=True,
        ),
        patch("tenant.lifecycle._dispatch_media_flush"),
        patch.object(
            TenantAdminSerializer,
            "update",
            autospec=True,
            side_effect=update_with_concurrent_suspension,
        ),
    ):
        response = client.patch(url, {"storeName": "Renamed"}, format="json")
        assert writer is not None
        writer.finish(WAIT)

    assert errors == []
    assert response.status_code == status.HTTP_200_OK
    assert blocked, "the concurrent suspension was not blocked by the lock"

    tenant.refresh_from_db()
    assert tenant.store_name == "Renamed"
    assert tenant.is_active is False
    assert tenant.suspended_at is not None
    assert tenant.suspended_reason == SuspendedReason.MANUAL
