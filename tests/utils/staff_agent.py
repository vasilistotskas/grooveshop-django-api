"""The store-admin agent surface's test base: a store, a team member and
their AI app's platform-issued token (``agent.staff_auth``).

Shared by ``tests/unit/agent/test_staff_agent_api.py`` (the read tools) and
``tests/integration/agent/actions/`` (the actions).
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from allauth.idp.oidc.models import Client, Token
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from agent.staff import STAFF_CLIENT_SCOPES, STAFF_SCOPE_PERMISSIONS
from tenant.models import Tenant, TenantDomain, UserTenantMembership
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

DOMAIN = "staff-agent.example"
RESOURCE = f"https://{DOMAIN}/mcp/admin"


def issue_token(
    client: Client,
    user,
    scopes: list[str],
    *,
    resources=(RESOURCE,),
    token_type=Token.Type.ACCESS_TOKEN,
    expires_in: int = 3600,
) -> tuple[Token, str]:
    """A token the platform's issuer gave *client* for *user*, and its
    value, which exists nowhere else."""
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=token_type,
        client=client,
        user=user,
        expires_at=timezone.now() + timedelta(seconds=expires_in),
    )
    token.set_value(raw)
    token.set_scopes(scopes)
    if resources:
        token.set_resources(list(resources))
    token.save()
    return token, raw


class StaffAgentTestCase(APITestCase):
    """A store with its AI-app switch on, a second store, a staff OAuth
    client, and helpers for a team member and their AI app's token.

    Subclasses hold the tests; the store is bound to the connection for
    each one.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.tenant = Tenant(
            schema_name="staff_agent_tenant",
            name="Staff Agent Tenant",
            slug="staff-agent-tenant",
            owner_email="owner-staff-agent@example.com",
        )
        cls.tenant.auto_create_schema = False
        cls.tenant.save()
        TenantDomain.objects.create(
            tenant=cls.tenant, domain=DOMAIN, is_primary=True
        )
        cls.other_tenant = Tenant(
            schema_name="staff_agent_other",
            name="Other Store",
            slug="staff-agent-other",
            owner_email="owner-staff-other@example.com",
        )
        cls.other_tenant.auto_create_schema = False
        cls.other_tenant.save()
        TenantDomain.objects.create(
            tenant=cls.other_tenant,
            domain="other-staff.example",
            is_primary=True,
        )
        cls.oidc_client = Client.objects.create(name="Staff agent")
        cls.oidc_client.set_scopes(list(STAFF_CLIENT_SCOPES))
        cls.oidc_client.save()
        # The store has let its team connect an AI app.
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)

    def setUp(self) -> None:
        # set_tenant() keeps connection.tenant and schema_name in step;
        # see tests/unit/agent/test_agent_api.py.
        self._prev_tenant = getattr(connection, "tenant", None)
        connection.set_tenant(self.tenant)
        self.addCleanup(self._restore_connection_tenant)

    def _restore_connection_tenant(self) -> None:
        if self._prev_tenant is not None:
            connection.set_tenant(self._prev_tenant)
        else:
            connection.set_schema_to_public()

    def _member(self, role: str, *, tenant=None, **user_fields):
        user = UserAccountFactory(is_staff=True, **user_fields)
        UserTenantMembership.objects.create(
            user=user, tenant=tenant or self.tenant, role=role, is_active=True
        )
        return user

    def _bearer(
        self,
        user,
        scopes=None,
        *,
        resources=(RESOURCE,),
        token_type=Token.Type.ACCESS_TOKEN,
        expires_in: int = 3600,
    ) -> Token:
        token, raw = issue_token(
            self.oidc_client,
            user,
            list(STAFF_SCOPE_PERMISSIONS) if scopes is None else scopes,
            resources=resources,
            token_type=token_type,
            expires_in=expires_in,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        return token

    def _assert_challenged(self, name: str) -> None:
        response = self.client.get(reverse(name))
        self.assertEqual(
            response.status_code, status.HTTP_401_UNAUTHORIZED, name
        )
        self.assertEqual(
            response["WWW-Authenticate"], 'Bearer realm="agent-staff"'
        )
