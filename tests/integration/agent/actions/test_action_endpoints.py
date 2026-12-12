"""``/api/v1/agent/staff/actions``: the catalogue an AI app is offered and
running an action, every refusal included, and the record each run
leaves.

The registry and its write scope are the tests' own
(``tests.utils.agent_actions``), the registry patched where the views look
it up: no action ships before django#988.
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock
from uuid import uuid4

from allauth.idp.oidc.models import Token
from django.core.cache.backends.locmem import LocMemCache
from django.urls import reverse
from rest_framework import serializers, status
from rest_framework.exceptions import APIException

from agent.actions.registry import Registry
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.staff import STAFF_SCOPE_PERMISSIONS
from agent.throttles import StaffAgentWriteThrottle
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.enum import TenantMembershipRole
from tenant.models import PlatformStaffToken
from tests.utils.agent_actions import (
    OWNER_ONLY_PERMISSION,
    SET_ALERT_LEVEL,
    TEST_SCOPE,
    declared,
    with_test_scope,
)
from tests.utils.redis import stopped_cache
from tests.utils.staff_agent import StaffAgentTestCase
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

#: Every scope but the tests' write scope (the real ones only).
OTHER_SCOPES = list(STAFF_SCOPE_PERMISSIONS)
SECRET_NOTE = "leave-the-back-door-open"
START_LEVEL = 1


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The draft changed."
    default_code = "revision_conflict"


def _conflicting_run(user: Any, data: dict[str, Any]) -> Product:
    product = data["product"]
    product.low_stock_threshold = data["level"]
    product.save(update_fields=["low_stock_threshold"])
    raise Conflict


OWNER_ONLY = declared(
    name="set_level_as_owner", permission=OWNER_ONLY_PERMISSION
)
CONFLICTING = declared(name="set_level_in_conflict", run=_conflicting_run)


def _popping_run(user: Any, data: dict[str, Any]) -> Product:
    """A service that consumes its input as it goes."""
    product = data.pop("product")
    product.low_stock_threshold = data.pop("level")
    product.save(update_fields=["low_stock_threshold"])
    return product


class FollowUpInputSerializer(serializers.Serializer):
    """An input naming a row whose primary key is a UUID."""

    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())
    level = serializers.IntegerField(min_value=0)
    follows = serializers.PrimaryKeyRelatedField(
        queryset=AgentChange.objects.all()
    )


POPPING = declared(name="set_level_popping", run=_popping_run)
FOLLOW_UP = declared(
    name="set_level_after_change",
    input_serializer=FollowUpInputSerializer,
    audit_fields=("product", "follows"),
)
#: A fake action behind a store feature the tests switch off.
GATED = declared(name="set_level_when_newsletter", features=("newsletter",))


class ActionEndpointsTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(with_test_scope())
        self.actions = Registry([SET_ALERT_LEVEL, OWNER_ONLY, CONFLICTING])
        for module in ("agent.actions.views", "agent.staff_views"):
            self.enterContext(mock.patch(f"{module}.REGISTRY", self.actions))
        self.product = ProductFactory(
            low_stock_threshold=START_LEVEL, num_images=0, num_reviews=0
        )

    def _catalogue(self) -> list[str]:
        response = self.client.get(reverse("agent-staff-actions"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [entry["name"] for entry in response.data["actions"]]

    def _run(self, name: str = SET_ALERT_LEVEL.name, **body: Any):
        return self.client.post(
            reverse("agent-staff-action-run", args=[name]),
            data=json.dumps(body or {"product": self.product.pk, "level": 7}),
            content_type="application/json",
        )

    def _assert_unchanged(self) -> None:
        self.product.refresh_from_db()
        self.assertEqual(self.product.low_stock_threshold, START_LEVEL)
        self.assertFalse(AgentChange.objects.exists())


class CatalogueTests(ActionEndpointsTestCase):
    def test_the_owner_with_every_scope_sees_every_action(self) -> None:
        self._bearer(self._member(TenantMembershipRole.OWNER))

        response = self.client.get(reverse("agent-staff-actions"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        entry = response.data["actions"][0]
        self.assertEqual(set(response.data), {"version", "actions"})
        self.assertEqual(entry["name"], "set_alert_level")
        self.assertEqual(entry["tier"], Tier.A)
        self.assertEqual(entry["scope"], TEST_SCOPE)
        self.assertIs(entry["destructive_hint"], True)
        self.assertIs(entry["idempotent_hint"], True)
        self.assertEqual(
            entry["title"], "Set a product's low-stock alert level"
        )
        body = response.json()["actions"][0]
        self.assertIs(body["destructiveHint"], True)
        self.assertIs(body["idempotentHint"], True)
        self.assertIn("level", body["inputSchema"]["properties"])
        self.assertIn("$defs", body["inputSchema"])
        self.assertEqual(
            [row["name"] for row in response.data["actions"]],
            [action.name for action in self.actions],
        )

    def test_a_scope_not_granted_hides_its_actions(self) -> None:
        self._bearer(self._member(TenantMembershipRole.OWNER), OTHER_SCOPES)

        self.assertEqual(self._catalogue(), [])

    def test_a_role_without_the_scope_permission_sees_none(self) -> None:
        """STAFF may only read store texts, so the scope opens nothing."""
        self._bearer(self._member(TenantMembershipRole.STAFF))

        self.assertEqual(self._catalogue(), [])

    def test_a_role_without_the_action_permission_misses_it(self) -> None:
        self._bearer(self._member(TenantMembershipRole.ADMIN))

        self.assertEqual(
            self._catalogue(), [SET_ALERT_LEVEL.name, CONFLICTING.name]
        )

    def test_a_store_that_has_not_turned_it_on_serves_nothing(self) -> None:
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)
        self._bearer(self._member(TenantMembershipRole.OWNER))

        self.assertEqual(
            self.client.get(reverse("agent-staff-actions")).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self._run().status_code, status.HTTP_404_NOT_FOUND)

    def test_the_version_is_stable_and_is_the_one_me_names(self) -> None:
        """Whatever the caller may use: the gateway keys its tool cache on
        it from ``me``, which it reads for every token anyway."""
        self._bearer(self._member(TenantMembershipRole.STAFF), OTHER_SCOPES)
        staff_view = self.client.get(reverse("agent-staff-actions"))
        me = self.client.get(reverse("agent-staff-me"))
        self._bearer(self._member(TenantMembershipRole.OWNER))
        owner_view = self.client.get(reverse("agent-staff-actions"))

        self.assertEqual(staff_view.data["version"], me.data["actions_version"])
        self.assertEqual(staff_view.data["version"], owner_view.data["version"])
        self.assertEqual(
            staff_view.data["version"], self.actions.catalogue().version
        )


class StoreFeatureTests(ActionEndpointsTestCase):
    """An action behind a store feature exists only while it is on."""

    def setUp(self) -> None:
        super().setUp()
        self.actions = Registry([SET_ALERT_LEVEL, GATED])
        for module in ("agent.actions.views", "agent.staff_views"):
            self.enterContext(mock.patch(f"{module}.REGISTRY", self.actions))
        self._bearer(self._member(TenantMembershipRole.OWNER))

    def test_on_it_is_listed_and_runs(self) -> None:
        switch_store_settings(NEWSLETTER_ENABLED=True)

        self.assertEqual(self._catalogue(), [SET_ALERT_LEVEL.name, GATED.name])
        self.assertEqual(self._run(GATED.name).status_code, status.HTTP_200_OK)

    def test_off_it_is_hidden_and_refused(self) -> None:
        switch_store_settings(NEWSLETTER_ENABLED=False)

        self.assertEqual(self._catalogue(), [SET_ALERT_LEVEL.name])
        response = self._run(GATED.name)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "not_found")
        self._assert_unchanged()


class AuditRecordTests(ActionEndpointsTestCase):
    """What the record keeps of the input, whatever the service does."""

    def setUp(self) -> None:
        super().setUp()
        self.actions = Registry([POPPING, FOLLOW_UP])
        for module in ("agent.actions.views", "agent.staff_views"):
            self.enterContext(mock.patch(f"{module}.REGISTRY", self.actions))
        self._bearer(self._member(TenantMembershipRole.OWNER))

    def test_ids_the_service_consumed_are_still_recorded(self) -> None:
        response = self._run(POPPING.name)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        change = AgentChange.objects.get()
        self.assertEqual(change.input_ids, {"product": self.product.pk})

    def test_a_uuid_primary_key_is_recorded_as_text(self) -> None:
        earlier = self._run(POPPING.name)
        earlier_id = earlier.json()["change"]

        response = self._run(
            FOLLOW_UP.name,
            product=self.product.pk,
            level=3,
            follows=earlier_id,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        change = AgentChange.objects.get(pk=response.json()["change"])
        self.assertEqual(
            change.input_ids,
            {"product": self.product.pk, "follows": earlier_id},
        )


class CredentialTests(ActionEndpointsTestCase):
    """Only a live access token the platform issued to an AI app opens the
    actions, on both endpoints."""

    def _assert_refused(self) -> None:
        self._assert_challenged("agent-staff-actions")
        self.assertEqual(self._run().status_code, status.HTTP_401_UNAUTHORIZED)
        self._assert_unchanged()

    def test_a_token_for_another_store(self) -> None:
        self._bearer(
            self._member(TenantMembershipRole.OWNER),
            resources=("https://other-staff.example/mcp/admin",),
        )

        self._assert_refused()

    def test_a_customer(self) -> None:
        """A shopper is no member of the team: never staff here."""
        self._bearer(UserAccountFactory())

        self._assert_refused()

    def test_an_expired_token(self) -> None:
        self._bearer(self._member(TenantMembershipRole.OWNER), expires_in=-60)

        self._assert_refused()

    def test_a_refresh_token_used_as_an_access_token(self) -> None:
        self._bearer(
            self._member(TenantMembershipRole.OWNER),
            token_type=Token.Type.REFRESH_TOKEN,
        )

        self._assert_refused()

    def test_a_staff_api_token(self) -> None:
        """The person's own API token is not their AI app's."""
        owner = self._member(TenantMembershipRole.OWNER)
        _, raw = PlatformStaffToken.objects.create(owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")

        self._assert_refused()

    def test_a_signed_in_session(self) -> None:
        self.client.force_login(self._member(TenantMembershipRole.OWNER))

        self._assert_refused()


class RunTests(ActionEndpointsTestCase):
    def test_a_tier_a_action_applies_and_is_recorded(self) -> None:
        owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(owner)

        response = self._run(
            product=self.product.pk, level=7, staffNote=SECRET_NOTE
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.product.refresh_from_db()
        self.assertEqual(self.product.low_stock_threshold, 7)
        change = AgentChange.objects.get()
        self.assertEqual(
            response.data,
            {
                "action": "set_alert_level",
                "tier": Tier.A,
                "state": ChangeState.APPLIED,
                "change": str(change.pk),
                "result": {"id": self.product.pk, "low_stock_threshold": 7},
            },
        )
        self.assertEqual(change.action, "set_alert_level")
        self.assertEqual(change.tier, Tier.A)
        self.assertEqual(change.state, ChangeState.APPLIED)
        self.assertEqual(change.staff_id, owner.pk)
        self.assertEqual(change.agent_client, self.oidc_client.name)
        self.assertEqual(change.agent_client_id, self.oidc_client.id)
        self.assertEqual(change.target_type, "product.Product")
        self.assertEqual(change.target_id, str(self.product.pk))
        self.assertEqual(change.input_ids, {"product": self.product.pk})

    def test_the_log_line_carries_ids_and_never_the_input(self) -> None:
        owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(owner)

        with self.assertLogs("agent.actions.run", "INFO") as logs:
            self._run(product=self.product.pk, level=7, staffNote=SECRET_NOTE)

        (record,) = logs.records
        fields = record.__dict__["fields"]
        change = AgentChange.objects.get()
        self.assertEqual(fields["action"], "set_alert_level")
        self.assertEqual(fields["outcome"], ChangeState.APPLIED)
        self.assertEqual(fields["change"], str(change.pk))
        self.assertEqual(fields["staff_id"], owner.pk)
        self.assertEqual(fields["agent_client_id"], self.oidc_client.id)
        self.assertEqual(fields["target"], f"product.Product:{self.product.pk}")
        self.assertNotIn(SECRET_NOTE, json.dumps(fields))
        self.assertNotIn(SECRET_NOTE, record.getMessage())

    def test_an_unknown_action(self) -> None:
        self._bearer(self._member(TenantMembershipRole.OWNER))

        response = self._run("delete_everything")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_action")

    def test_a_scope_not_granted(self) -> None:
        self._bearer(self._member(TenantMembershipRole.OWNER), OTHER_SCOPES)

        response = self._run()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "scope_not_granted")
        self._assert_unchanged()

    def test_a_role_without_the_scope_permission(self) -> None:
        self._bearer(self._member(TenantMembershipRole.STAFF))

        response = self._run()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "permission_denied")
        self._assert_unchanged()

    def test_a_role_without_the_action_permission(self) -> None:
        self._bearer(self._member(TenantMembershipRole.ADMIN))

        response = self._run(OWNER_ONLY.name)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "permission_denied")
        self._assert_unchanged()

    def test_a_superuser_gets_their_store_role_only(self) -> None:
        self._bearer(
            self._member(TenantMembershipRole.ADMIN, is_superuser=True)
        )

        response = self._run(OWNER_ONLY.name)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_an_input_the_action_refuses(self) -> None:
        self._bearer(self._member(TenantMembershipRole.OWNER))

        response = self._run(product=self.product.pk, level=-1)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body = response.json()
        self.assertEqual(body["code"], "min_value")
        self.assertEqual(body["fields"]["level"][0]["code"], "min_value")
        self._assert_unchanged()

    def test_a_service_error_rolls_back_the_change_and_its_record(
        self,
    ) -> None:
        self._bearer(self._member(TenantMembershipRole.OWNER))

        with self.assertLogs("agent.actions.run", "WARNING") as logs:
            response = self._run(CONFLICTING.name)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "revision_conflict")
        self._assert_unchanged()
        (record,) = logs.records
        self.assertEqual(record.__dict__["fields"]["outcome"], "failed")
        self.assertEqual(record.__dict__["fields"]["code"], "revision_conflict")


class ThrottleTests(ActionEndpointsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._bearer(self._member(TenantMembershipRole.OWNER))
        # The suite runs with every rate off: a class-level rate.
        self.enterContext(
            mock.patch.object(
                StaffAgentWriteThrottle, "rate", "2/minute", create=True
            )
        )

    def test_writes_have_a_budget_of_their_own(self) -> None:
        """A private cache, as the suite's Redis is shared (the cart
        token's pattern)."""
        with mock.patch.object(
            StaffAgentWriteThrottle,
            "cache",
            LocMemCache(f"agent-write-throttle-{uuid4()}", {}),
            create=True,
        ):
            statuses = [self._run().status_code for _ in range(3)]
            catalogue = self.client.get(reverse("agent-staff-actions"))

        self.assertEqual(
            statuses,
            [
                status.HTTP_200_OK,
                status.HTTP_200_OK,
                status.HTTP_429_TOO_MANY_REQUESTS,
            ],
        )
        self.assertEqual(catalogue.status_code, status.HTTP_200_OK)

    def test_a_write_is_refused_while_redis_is_down(self) -> None:
        """The write budget fails closed: a coded 503, nothing written."""
        with mock.patch.object(
            StaffAgentWriteThrottle, "cache", stopped_cache(), create=True
        ):
            response = self._run()

        self.assertEqual(
            response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
        )
        self.assertEqual(response.json()["code"], "temporarily_unavailable")
        self._assert_unchanged()
