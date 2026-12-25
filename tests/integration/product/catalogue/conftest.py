from __future__ import annotations

from pathlib import Path

import pytest
from django.core.cache import cache
from django.utils import translation

from tenant.enum import TenantMembershipRole
from tenant.models import TenantDomain
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)

HOST = "catalogue-store.example.com"


@pytest.fixture(autouse=True)
def tenant(db):
    tenant = store_tenant(
        "catalogue_store", default_locale="el", available_locales=["el", "en"]
    )
    TenantDomain.objects.create(tenant=tenant, domain=HOST, is_primary=True)
    previous = bind_store_tenant(tenant)
    cache.clear()
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture(autouse=True)
def private_root(settings, tmp_path) -> Path:
    settings.PRIVATE_MEDIA_ROOT = str(tmp_path / "private")
    return tmp_path / "private"


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture
def owner(tenant):
    return store_staff(
        tenant, role=TenantMembershipRole.OWNER, email="owner@example.com"
    )
