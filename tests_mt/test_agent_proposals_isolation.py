"""A proposal an AI app made lives in its store's schema and is read
there, through the real schemas and hosts.

The main suite runs every app's tables in ``public``, so it cannot show
that a person who works for two stores, with one AI app connected to both,
cannot read one store's proposal from the other. Here the same person
and the same OAuth client hold a token for each store; the proposal id of
store A, presented to store B's host, finds nothing, and no token decides
a proposal in either store.
"""

from __future__ import annotations

import json
import secrets
from datetime import timedelta
from unittest import mock

import pytest
from allauth.idp.oidc.models import Client, Token
from django.urls import reverse
from django.utils import timezone
from django_tenants.test.client import TenantClient
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)
from rest_framework import status

from agent.actions.registry import Registry
from agent.enum import ChangeState
from agent.models import AgentChange
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.models import UserTenantMembership
from tests.utils.agent_actions import (
    SET_ALERT_LEVEL_LIVE,
    TEST_SCOPE,
    with_test_scope,
)
from tests.utils.store_settings import switch_store_settings
from user.models import UserAccount

pytestmark = pytest.mark.django_db

START_LEVEL = 1
PROPOSED_LEVEL = 7


def _resource(tenant) -> str:
    return f"https://{tenant.get_primary_domain().domain}/mcp/admin"


def _owner_of(email: str, *tenants) -> UserAccount:
    with schema_context(get_public_schema_name()):
        user = UserAccount.objects.create_user(
            email=email, password=secrets.token_urlsafe(16), is_staff=True
        )
        for tenant in tenants:
            UserTenantMembership.objects.create(
                user=user, tenant=tenant, role="owner", is_active=True
            )
    return user


def _token(user, tenant, client: Client) -> str:
    """The person's token for *tenant*, issued to the one AI app."""
    raw = secrets.token_urlsafe(32)
    with schema_context(get_public_schema_name()):
        token = Token(
            type=Token.Type.ACCESS_TOKEN,
            client=client,
            user=user,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        token.set_value(raw)
        token.set_scopes([TEST_SCOPE])
        token.set_resources([_resource(tenant)])
        token.save()
    return raw


def _post(tenant, token: str, route: str, *args, body=None):
    return TenantClient(tenant).post(
        reverse(route, args=args),
        data=json.dumps(body or {}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )


def _level(tenant, product_id) -> int:
    with tenant_context(tenant):
        return Product.objects.get(pk=product_id).low_stock_threshold


@pytest.fixture
def stores(mt_tenant, mt_tenant_b):
    """One person on both teams, one AI app connected to both, and a
    product in each store."""
    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)
    person = _owner_of("mt-proposals@example.com", mt_tenant, mt_tenant_b)
    with schema_context(get_public_schema_name()):
        app = Client.objects.create(name="One AI app")
        app.set_scopes([TEST_SCOPE])
        app.save()
    products = {}
    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            products[tenant.schema_name] = ProductFactory(
                low_stock_threshold=START_LEVEL, num_images=0, num_reviews=0
            ).pk
    return {
        "a": (
            mt_tenant,
            _token(person, mt_tenant, app),
            products[mt_tenant.schema_name],
        ),
        "b": (
            mt_tenant_b,
            _token(person, mt_tenant_b, app),
            products[mt_tenant_b.schema_name],
        ),
    }


@pytest.fixture(autouse=True)
def registry():
    with with_test_scope():
        actions = Registry([SET_ALERT_LEVEL_LIVE])
        with (
            mock.patch("agent.actions.views.REGISTRY", actions),
            mock.patch("agent.actions.proposals.REGISTRY", actions),
            mock.patch("agent.staff_views.REGISTRY", actions),
        ):
            yield actions


def _propose(tenant, token, product_id):
    return _post(
        tenant,
        token,
        "agent-staff-action-run",
        SET_ALERT_LEVEL_LIVE.name,
        body={"product": product_id, "level": PROPOSED_LEVEL},
    )


def test_a_proposal_is_recorded_in_its_own_store_only(stores):
    store_a, token_a, product_a = stores["a"]
    store_b, _token_b, _product_b = stores["b"]

    response = _propose(store_a, token_a, product_a)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    with tenant_context(store_a):
        assert AgentChange.objects.filter(
            pk=response.json()["change"], state=ChangeState.PROPOSED
        ).exists()
    with tenant_context(store_b):
        assert not AgentChange.objects.exists()
    assert _level(store_a, product_a) == START_LEVEL


def _get(tenant, token: str, proposal: str):
    return TenantClient(tenant).get(
        reverse("agent-staff-proposal", args=[proposal]),
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )


def test_another_stores_proposal_cannot_be_read_from_here(stores):
    store_a, token_a, product_a = stores["a"]
    store_b, token_b, _product_b = stores["b"]
    proposal = _propose(store_a, token_a, product_a).json()["change"]

    response = _get(store_b, token_b, proposal)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "unknown_proposal"


def test_the_proposal_reads_in_its_own_store(stores):
    store_a, token_a, product_a = stores["a"]
    proposal = _propose(store_a, token_a, product_a).json()["change"]

    response = _get(store_a, token_a, proposal)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["state"] == ChangeState.PROPOSED
    assert _level(store_a, product_a) == START_LEVEL


def test_no_token_decides_a_proposal_in_any_store(stores):
    """The person decides it in their own admin session; the routes a
    token reaches only propose and read."""
    store_a, token_a, product_a = stores["a"]
    store_b, token_b, product_b = stores["b"]
    proposal = _propose(store_a, token_a, product_a).json()["change"]

    for tenant, token in ((store_a, token_a), (store_b, token_b)):
        response = TenantClient(tenant).post(
            f"/api/v1/agent/staff/proposals/{proposal}/confirm",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    assert _level(store_a, product_a) == START_LEVEL
    assert _level(store_b, product_b) == START_LEVEL
    with tenant_context(store_a):
        assert (
            AgentChange.objects.get(pk=proposal).state == ChangeState.PROPOSED
        )
