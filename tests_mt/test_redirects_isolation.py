"""Redirects, in two real store schemas.

Each store has its own: the same old address leads somewhere else in each, a
save moves only its own store's chain, and a store's map names only its own
redirects. The main suite has no tenant schemas.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from django_tenants.utils import tenant_context
from rest_framework.test import APIClient

from redirects import services
from redirects.models import Redirect

pytestmark = pytest.mark.django_db


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b):
    yield mt_tenant, mt_tenant_b

    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            Redirect.objects.all().delete()


def _map(tenant) -> dict:
    host = tenant.domains.get(is_primary=True).domain
    response = APIClient().get(
        reverse("redirects:redirect-map"), HTTP_HOST=host
    )
    assert response.status_code == 200
    return response.json()


def test_each_store_has_its_own_redirects(two_stores):
    first, second = two_stores
    with tenant_context(first):
        services.import_redirects("/old /in-first", permanent=True)
    with tenant_context(second):
        services.import_redirects("/old /in-second", permanent=False)
        # Moves nothing of the first store, whose "/old" leads elsewhere.
        moved = services.import_redirects(
            "/in-first /elsewhere", permanent=True
        )

    assert moved == services.ImportResult(created=1)
    assert _map(first) == {"/old": {"to": "/in-first", "permanent": True}}
    assert _map(second) == {
        "/old": {"to": "/in-second", "permanent": False},
        "/in-first": {"to": "/elsewhere", "permanent": True},
    }
