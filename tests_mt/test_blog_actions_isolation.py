"""The blog actions stay inside their store.

A draft an AI app writes lands in the schema of the store its token was
connected to, and an id from another store (a category, a post, a library
image) names nothing there. The main suite runs every app's tables in
``public`` and cannot see the difference.
"""

from __future__ import annotations

import json
import secrets
from datetime import timedelta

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

from agent.models import AgentChange
from agent.staff import STAFF_SCOPE_PERMISSIONS
from blog.factories.category import BlogCategoryFactory
from blog.models.post import BlogPost
from tenant.models import UserTenantMembership
from tests.utils.store_settings import switch_store_settings
from user.models import UserAccount

pytestmark = pytest.mark.django_db

PASSWORD = secrets.token_urlsafe(16)
TEXTS = {"el": {"title": "Πρόχειρο"}}


@pytest.fixture(autouse=True)
def _stores_allow_staff_ai_access(mt_tenant, mt_tenant_b):
    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)


def _token(tenant, email: str) -> str:
    """An access token for a new owner of *tenant*, for every scope."""
    scopes = list(STAFF_SCOPE_PERMISSIONS)
    with schema_context(get_public_schema_name()):
        user = UserAccount.objects.create_user(
            email=email, password=PASSWORD, is_staff=True
        )
        UserTenantMembership.objects.create(
            user=user, tenant=tenant, role="owner", is_active=True
        )
        client = Client.objects.create(name="Blog test agent")
        client.set_scopes(scopes)
        client.save()
        raw = secrets.token_urlsafe(32)
        token = Token(
            type=Token.Type.ACCESS_TOKEN,
            client=client,
            user=user,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        token.set_value(raw)
        token.set_scopes(scopes)
        token.set_resources(
            [f"https://{tenant.get_primary_domain().domain}/mcp/admin"]
        )
        token.save()
    return raw


def _run(tenant, token: str, name: str, body: dict):
    return TenantClient(tenant).post(
        reverse("agent-staff-action-run", args=[name]),
        data=json.dumps(body),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )


def _read(tenant, token: str, name: str, body: dict):
    return TenantClient(tenant).post(
        reverse("agent-staff-action-read", args=[name]),
        data=json.dumps(body),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )


def test_a_draft_lands_in_its_own_store_only(mt_tenant, mt_tenant_b):
    token = _token(mt_tenant, "blog-owner-a@example.com")

    response = _run(mt_tenant, token, "create_post", {"translations": TEXTS})

    assert response.status_code == 200, response.content
    with schema_context(mt_tenant.schema_name):
        assert BlogPost.objects.filter(is_published=False).count() == 1
        assert AgentChange.objects.count() == 1
    with schema_context(mt_tenant_b.schema_name):
        assert not BlogPost.objects.exists()
        assert not AgentChange.objects.exists()


def test_another_stores_category_names_nothing(mt_tenant, mt_tenant_b):
    with schema_context(mt_tenant_b.schema_name):
        foreign = BlogCategoryFactory()
    token = _token(mt_tenant, "blog-owner-a2@example.com")

    response = _run(
        mt_tenant,
        token,
        "create_post",
        {"translations": TEXTS, "category": foreign.pk},
    )

    assert response.status_code == 400
    assert "category" in response.json()["fields"]
    with schema_context(mt_tenant.schema_name):
        assert not BlogPost.objects.exists()


def test_another_stores_draft_cannot_be_changed(mt_tenant, mt_tenant_b):
    token_a = _token(mt_tenant, "blog-owner-a3@example.com")
    token_b = _token(mt_tenant_b, "blog-owner-b3@example.com")
    created = _run(mt_tenant_b, token_b, "create_post", {"translations": TEXTS})
    assert created.status_code == 200, created.content
    foreign_id = created.json()["result"]["id"]

    response = _run(
        mt_tenant,
        token_a,
        "update_draft_post",
        {"post": foreign_id, "translations": {"el": {"title": "Hijacked"}}},
    )

    assert response.status_code == 400
    assert "post" in response.json()["fields"]
    with schema_context(mt_tenant_b.schema_name):
        post = BlogPost.objects.get(pk=foreign_id)
        assert post.safe_translation_getter("title", language_code="el") == (
            "Πρόχειρο"
        )


def test_another_stores_posts_are_not_readable(mt_tenant, mt_tenant_b):
    token_a = _token(mt_tenant, "blog-owner-a4@example.com")
    token_b = _token(mt_tenant_b, "blog-owner-b4@example.com")
    created = _run(mt_tenant_b, token_b, "create_post", {"translations": TEXTS})
    foreign_id = created.json()["result"]["id"]

    listed = _read(mt_tenant, token_a, "list_posts", {})
    one = _read(mt_tenant, token_a, "get_post", {"post": foreign_id})
    own = _read(mt_tenant_b, token_b, "list_posts", {})

    assert listed.status_code == 200
    assert listed.json()["result"] == {"count": 0, "results": []}
    assert one.status_code == 400
    assert "post" in one.json()["fields"]
    assert own.json()["result"]["count"] == 1
