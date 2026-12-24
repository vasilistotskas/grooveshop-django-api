from __future__ import annotations

import pytest
from django.core.cache import cache
from django.utils import translation

from tenant.models import TenantDomain
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)

HOST = "redirects-store.example.com"


@pytest.fixture
def tenant(db):
    tenant = store_tenant("redirects_store", available_locales=["el", "en"])
    TenantDomain.objects.create(tenant=tenant, domain=HOST, is_primary=True)
    previous = bind_store_tenant(tenant)
    cache.clear()
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield
