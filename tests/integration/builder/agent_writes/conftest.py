"""The store that turned AI access on, and the app its person connected."""

from __future__ import annotations

import pytest
from allauth.idp.oidc.models import Client

from agent.staff import STAFF_CLIENT_SCOPES
from tenant.models import TenantDomain
from tests.integration.builder.agent_writes.support import DOMAIN
from tests.utils.store_settings import switch_store_settings


@pytest.fixture(autouse=True)
def domain(tenant):
    TenantDomain.objects.create(tenant=tenant, domain=DOMAIN, is_primary=True)


@pytest.fixture
def staff_ai_access(tenant):
    switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)


@pytest.fixture
def app() -> Client:
    client = Client.objects.create(name="Claude")
    client.set_scopes(list(STAFF_CLIENT_SCOPES))
    client.save()
    return client
