"""Tests for the agent-facing scoped API (``/api/v1/agent/*``).

The agent surface accepts ONLY ``allauth.idp`` OIDC access tokens (the
tokens AI agents obtain by linking a shopper's account through the
authorization-code + PKCE flow). Knox / session auth must NOT work here
— the isolation is what keeps agent scopes least-privilege.
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from decimal import Decimal

from allauth.idp.oidc.models import Client, Token
from django.core.exceptions import ValidationError
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APITestCase

from agent.oidc import LINKING_CLIENT_SCOPES, AgentOIDCAdapter
from order.factories.order import OrderFactory
from product.factories.favourite import ProductFavouriteFactory
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.enum import TenantMembershipRole
from tenant.models import Tenant, TenantDomain, UserTenantMembership
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory


def _mint_token(
    user,
    client: Client,
    scopes: list[str],
    expires_in: int = 3600,
    resources: list[str] | None = None,
) -> str:
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN,
        client=client,
        user=user,
        expires_at=timezone.now() + timedelta(seconds=expires_in),
    )
    token.set_value(raw)
    token.set_scopes(scopes)
    if resources:
        token.set_resources(resources)
    token.save()
    return raw


class AgentAPITestCase(APITestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserAccountFactory()
        cls.oidc_client = Client.objects.create(name="Test agent")
        cls.oidc_client.set_scopes(
            ["profile", "orders:read", "loyalty:read", "favourites:read"]
        )
        cls.oidc_client.save()
        # The agent surface pairs every scope permission with
        # HasTenantAccess — build a tenant + active membership and bind
        # the tenant to the connection (unit tests strip the
        # TenantMainMiddleware that normally does this).
        cls.tenant = Tenant(
            schema_name="agent_test_tenant",
            name="Agent Test Tenant",
            slug="agent-test-tenant",
            owner_email="owner-agent-test@example.com",
            loyalty_enabled=True,
        )
        cls.tenant.auto_create_schema = False
        cls.tenant.save()
        TenantDomain.objects.create(
            tenant=cls.tenant, domain="agent-test.example", is_primary=True
        )
        # A store that runs the programme: plan flag above, switch here.
        switch_store_settings(LOYALTY_ENABLED=True)
        UserTenantMembership.objects.create(
            user=cls.user,
            tenant=cls.tenant,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )

    def setUp(self) -> None:
        # Use set_tenant(), NOT ``connection.tenant = …``.
        # ``connection.tenant`` and ``connection.schema_name`` are two
        # independent attributes on django-tenants' DatabaseWrapper,
        # kept in step only by set_tenant(). Assigning the first
        # directly left schema_name pointing at this class's tenant for
        # the rest of the worker's session: the cleanup restored
        # ``tenant`` to public while ``schema_name`` stayed
        # "agent_test_tenant", and every later test that saved a Tenant
        # died with "Can't create tenant outside the public schema"
        # (10 errors in tests/unit/tenant/test_membership.py, reproducible
        # by running that file after this one).
        self._prev_tenant = getattr(connection, "tenant", None)
        connection.set_tenant(self.tenant)
        self.addCleanup(self._restore_connection_tenant)

    def _restore_connection_tenant(self) -> None:
        if self._prev_tenant is not None:
            connection.set_tenant(self._prev_tenant)
        else:
            connection.set_schema_to_public()

    def _bearer(self, scopes: list[str], **kwargs) -> None:
        raw = _mint_token(self.user, self.oidc_client, scopes, **kwargs)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")

    def test_anonymous_is_rejected_with_401_challenge(self) -> None:
        # Exactly 401 with a Bearer challenge — the agent gateway relies
        # on the 401 to trigger the RFC 9728 re-auth flow; a 403 would
        # make a bad token look like a merely under-scoped one.
        for name in (
            "agent-me",
            "agent-orders",
            "agent-loyalty",
            "agent-favourites",
        ):
            response = self.client.get(reverse(name))
            self.assertEqual(
                response.status_code, status.HTTP_401_UNAUTHORIZED, name
            )
            self.assertIn("Bearer", response["WWW-Authenticate"])

    def test_invalid_token_is_401(self) -> None:
        self.client.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_wrong_scope_is_rejected(self) -> None:
        self._bearer(["profile"])
        response = self.client.get(reverse("agent-orders"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_expired_token_is_401(self) -> None:
        self._bearer(["profile"], expires_in=-60)
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_session_auth_is_not_accepted(self) -> None:
        # The agent surface must be OIDC-token-only: a logged-in browser
        # session (or any non-OIDC credential) does not authenticate.
        self.client.force_login(self.user)
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_me_returns_linked_profile(self) -> None:
        self._bearer(["profile"])
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.user.id)
        self.assertEqual(response.data["email"], self.user.email)

    def test_token_bound_to_the_store_mcp_server_is_accepted(self) -> None:
        # What a real MCP client holds: it must send the server's URL as
        # the RFC 8707 resource, and the gateway forwards the token here.
        # The request arrives on another host and scheme than the token's,
        # as it can in production, and that must not matter.
        self._bearer(["profile"], resources=["https://agent-test.example/mcp"])
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.user.id)

    def test_a_client_naming_no_scopes_can_ask_for_the_linking_scopes(
        self,
    ) -> None:
        response = self.client.post(
            "/identity/o/api/clients",
            {
                "client_name": "No scope",
                "redirect_uris": ["http://127.0.0.1:1/callback"],
                "token_endpoint_auth_method": "none",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.json()["scope"], " ".join(LINKING_CLIENT_SCOPES)
        )

    def test_a_client_naming_its_scopes_keeps_them(self) -> None:
        response = self.client.post(
            "/identity/o/api/clients",
            {
                "client_name": "Narrow",
                "redirect_uris": ["http://127.0.0.1:1/callback"],
                "token_endpoint_auth_method": "none",
                "scope": "profile orders:read",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["scope"], "profile orders:read")

    def test_a_client_naming_offline_access_registers(self) -> None:
        # Hosted AI apps ask for offline_access on every authorization; a
        # client registered without it would be refused there.
        response = self.client.post(
            "/identity/o/api/clients",
            {
                "client_name": "Hosted app",
                "redirect_uris": ["http://127.0.0.1:1/callback"],
                "token_endpoint_auth_method": "none",
                "scope": "openid orders:read offline_access",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.json()["scope"], "openid orders:read offline_access"
        )

    def test_a_store_client_cannot_register_for_a_staff_scope(self) -> None:
        # A staff scope on a store's token would open nothing (staff tokens
        # live in the public schema), and the store's issuer refuses it at
        # registration besides.
        response = self.client.post(
            "/identity/o/api/clients",
            {
                "client_name": "Overreach",
                "redirect_uris": ["http://127.0.0.1:1/callback"],
                "token_endpoint_auth_method": "none",
                "scope": "openid admin:orders:read",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_server_metadata_names_the_linking_scopes(self) -> None:
        response = self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["scopes_supported"], list(LINKING_CLIENT_SCOPES)
        )

    def test_only_the_stores_mcp_server_is_issued_a_token(self) -> None:
        adapter = AgentOIDCAdapter()
        adapter.validate_resource_uris(uris=["https://agent-test.example/mcp"])
        adapter.validate_resource_uris(uris=[])
        with self.assertRaises(ValidationError):
            adapter.validate_resource_uris(uris=["https://other.example/mcp"])

    def test_token_bound_to_another_store_is_refused(self) -> None:
        self._bearer(["profile"], resources=["https://other.example/mcp"])
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_token_bound_to_another_resource_of_the_store_is_refused(
        self,
    ) -> None:
        self._bearer(
            ["profile"], resources=["https://agent-test.example/other"]
        )
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_token_bound_to_the_request_host_is_refused(self) -> None:
        # What the store advertises decides, not what a caller sends.
        self._bearer(["profile"], resources=["http://testserver/mcp"])
        response = self.client.get(reverse("agent-me"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_orders_returns_only_own_orders(self) -> None:
        own = OrderFactory(user=self.user)
        OrderFactory(user=UserAccountFactory())  # someone else's
        self._bearer(["orders:read"])
        response = self.client.get(reverse("agent-orders"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [row["id"] for row in response.data]
        self.assertIn(own.id, ids)
        self.assertEqual(len(ids), 1)

    def test_favourites_lists_active_products_only(self) -> None:
        active = ProductFactory(active=True, stock=5)
        inactive = ProductFactory(active=False)
        ProductFavouriteFactory(user=self.user, product=active)
        ProductFavouriteFactory(user=self.user, product=inactive)
        ProductFavouriteFactory(product=active)  # someone else's

        self._bearer(["favourites:read"])
        response = self.client.get(reverse("agent-favourites"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        row = response.data[0]
        self.assertEqual(row["product_id"], active.id)
        self.assertTrue(row["in_stock"])
        for key in (
            "name",
            "final_price",
            "effective_price",
            "prior_price",
            "announced_discount_percent",
            "reduction_started_at",
            "currency",
            "added_at",
        ):
            self.assertIn(key, row)

    def test_favourites_expose_the_announced_reduction(self) -> None:
        product = ProductFactory(active=True, stock=5)
        # A queryset update leaves the stored price record as the test
        # sets it; the view must report it unchanged.
        started = timezone.now() - timedelta(days=3)
        Product.objects.filter(pk=product.pk).update(
            effective_price=Decimal("80.00"),
            prior_price=Decimal("100.00"),
            reduction_started_at=started,
        )
        ProductFavouriteFactory(user=self.user, product=product)

        self._bearer(["favourites:read"])
        response = self.client.get(reverse("agent-favourites"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = response.data[0]
        self.assertEqual(Decimal(str(row["effective_price"])), Decimal(80))
        self.assertEqual(Decimal(str(row["prior_price"])), Decimal(100))
        self.assertEqual(row["announced_discount_percent"], 20)
        self.assertEqual(parse_datetime(row["reduction_started_at"]), started)

    def test_favourites_say_the_price_per_unit_before_and_after(self) -> None:
        product = ProductFactory(
            active=True,
            stock=5,
            net_quantity=Decimal(500),
            net_quantity_unit="g",
        )
        Product.objects.filter(pk=product.pk).update(
            effective_price=Decimal("8.00"), prior_price=Decimal("10.00")
        )
        ProductFavouriteFactory(user=self.user, product=product)

        self._bearer(["favourites:read"])
        response = self.client.get(reverse("agent-favourites"))

        self.assertEqual(
            response.data[0]["price_per_unit"],
            {
                "amount": Decimal("16.00"),
                "prior_amount": Decimal("20.00"),
                "per": "kg",
                "quantity": Decimal("500.000"),
                "unit": "g",
            },
        )

    def test_favourites_report_no_announcement_without_prior_price(
        self,
    ) -> None:
        product = ProductFactory(active=True, stock=5)
        Product.objects.filter(pk=product.pk).update(
            prior_price=None, reduction_started_at=timezone.now()
        )
        ProductFavouriteFactory(user=self.user, product=product)

        self._bearer(["favourites:read"])
        response = self.client.get(reverse("agent-favourites"))
        row = response.data[0]
        self.assertIsNone(row["prior_price"])
        self.assertIsNone(row["announced_discount_percent"])
        self.assertIsNone(row["reduction_started_at"])

    def test_favourites_requires_scope(self) -> None:
        self._bearer(["profile"])
        response = self.client.get(reverse("agent-favourites"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_loyalty_is_404_while_the_store_has_the_programme_off(
        self,
    ) -> None:
        switch_store_settings(LOYALTY_ENABLED=False)
        self._bearer(["loyalty:read"])

        response = self.client.get(reverse("agent-loyalty"))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_favourites_are_404_while_the_store_has_them_off(self) -> None:
        switch_store_settings(FAVOURITES_ENABLED=False)
        self._bearer(["favourites:read"])

        response = self.client.get(reverse("agent-favourites"))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_loyalty_returns_summary_shape(self) -> None:
        self._bearer(["loyalty:read"])
        response = self.client.get(reverse("agent-loyalty"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for key in (
            "points_balance",
            "total_xp",
            "level",
            "tier",
            "points_to_next_tier",
        ):
            self.assertIn(key, response.data)

    def test_valid_token_needs_no_membership(self) -> None:
        # Membership is a STAFF grant held by platform-public
        # identities; shoppers hold none and cannot (the table is in the
        # public schema with an FK to the public user table, while
        # shoppers live in the tenant schema). Requiring one here denied
        # every legitimate customer.
        #
        # Isolation is structural instead: allauth.idp.oidc is in
        # TENANT_APPS, so a token issued by one store does not exist in
        # another's tables and cannot authenticate there at all.
        UserTenantMembership.objects.filter(
            user=self.user, tenant=self.tenant
        ).update(is_active=False)
        self._bearer(["profile", "orders:read"])
        for name in ("agent-me", "agent-orders"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, status.HTTP_200_OK, name)


class AuthorizeLoginRedirectTestCase(APITestCase):
    def test_anonymous_authorize_redirects_to_shopper_login(self) -> None:
        """The OIDC authorize view must send anonymous users to allauth's
        shopper login — the admin login (the old global LOGIN_URL) rejects
        non-staff, which would dead-end every account-linking flow."""
        response = self.client.get("/identity/o/authorize", {"client_id": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response["Location"].startswith("/accounts/login/"),
            response["Location"],
        )
