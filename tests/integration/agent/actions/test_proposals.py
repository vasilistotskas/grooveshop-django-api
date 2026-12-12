"""A tier B action is proposed, never run on the AI app's word, and a person
confirms it: ``POST /api/v1/agent/staff/actions/<name>`` answers 202, and
``POST /api/v1/agent/staff/proposals/<id>/confirm`` applies it, every
refusal included (a decided or overdue proposal, a role or scope lost
since, a state that moved on, another person's proposal).

The registry and its write scope are the tests' own
(``tests.utils.agent_actions``), the registry patched where the views and
the apply path look it up.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest import mock
from uuid import uuid4

from allauth.idp.oidc.models import Client
from django.core.cache.backends.locmem import LocMemCache
from django.urls import reverse
from django.utils import timezone
from extra_settings.models import Setting
from rest_framework import status
from rest_framework.exceptions import APIException

from agent.actions.registry import Registry
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.staff import STAFF_CLIENT_SCOPES, STAFF_SCOPE_PERMISSIONS
from agent.throttles import StaffAgentWriteThrottle
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from tests.utils.agent_actions import (
    SET_ALERT_LEVEL,
    SET_ALERT_LEVEL_LIVE,
    TEST_SCOPE,
    alert_level_now,
    declared,
    with_test_scope,
)
from tests.utils.redis import stopped_cache
from tests.utils.staff_agent import StaffAgentTestCase
from tests.utils.store_settings import switch_store_settings

START_LEVEL = 1
PROPOSED_LEVEL = 7
LATER_LEVEL = 3
TTL_MINUTES = 15
OTHER_SCOPES = list(STAFF_SCOPE_PERMISSIONS)


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The draft changed."
    default_code = "revision_conflict"


def _failing_run(user: Any, data: dict[str, Any]) -> Product:
    product = data["product"]
    product.low_stock_threshold = data["level"]
    product.save(update_fields=["low_stock_threshold"])
    raise Conflict


FAILING = declared(
    name="set_level_in_conflict",
    tier=Tier.B,
    current_state=alert_level_now,
    run=_failing_run,
)
GATED = declared(
    name="set_level_when_newsletter",
    tier=Tier.B,
    current_state=alert_level_now,
    features=("newsletter",),
)


class ProposalTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(with_test_scope())
        self.actions = Registry(
            [SET_ALERT_LEVEL, SET_ALERT_LEVEL_LIVE, FAILING, GATED]
        )
        for module in (
            "agent.actions.views",
            "agent.actions.proposals",
            "agent.staff_views",
        ):
            self.enterContext(mock.patch(f"{module}.REGISTRY", self.actions))
        self.product = ProductFactory(
            low_stock_threshold=START_LEVEL, num_images=0, num_reviews=0
        )
        self.owner = self._member(TenantMembershipRole.OWNER)
        self.token = self._bearer(self.owner)

    def _propose(
        self, name: str = SET_ALERT_LEVEL_LIVE.name, **body: Any
    ) -> Any:
        return self.client.post(
            reverse("agent-staff-action-run", args=[name]),
            data=json.dumps(
                body or {"product": self.product.pk, "level": PROPOSED_LEVEL}
            ),
            content_type="application/json",
        )

    def _proposal(
        self, name: str = SET_ALERT_LEVEL_LIVE.name, **body: Any
    ) -> AgentChange:
        """The proposal an owner's AI app made, as the endpoint records it."""
        response = self._propose(name, **body)
        self.assertEqual(
            response.status_code, status.HTTP_202_ACCEPTED, response.content
        )
        return AgentChange.objects.get(pk=response.data["change"])

    def _confirm(self, change: AgentChange | str):
        pk = change.pk if isinstance(change, AgentChange) else change
        return self.client.post(
            reverse("agent-staff-proposal-confirm", args=[pk])
        )

    def _level(self) -> int:
        self.product.refresh_from_db()
        return self.product.low_stock_threshold


class ProposeTests(ProposalTestCase):
    def test_a_tier_b_action_is_proposed_and_changes_nothing(self) -> None:
        response = self._propose()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        change = AgentChange.objects.get()
        self.assertEqual(
            set(response.data),
            {"action", "tier", "state", "change", "expires_at", "admin_url"},
        )
        self.assertEqual(response.data["state"], ChangeState.PROPOSED)
        self.assertEqual(response.data["tier"], Tier.B)
        self.assertEqual(str(change.pk), str(response.data["change"]))
        self.assertTrue(
            response.data["admin_url"].endswith(
                f"/admin/agent/agentchange/{change.pk}/change/"
            )
        )
        self.assertEqual(self._level(), START_LEVEL)

    def test_the_proposal_records_who_asked_and_what(self) -> None:
        change = self._proposal()

        self.assertEqual(change.state, ChangeState.PROPOSED)
        self.assertEqual(change.action, SET_ALERT_LEVEL_LIVE.name)
        self.assertEqual(change.staff_id, self.owner.pk)
        self.assertEqual(change.agent_client, self.oidc_client.name)
        self.assertEqual(change.agent_client_id, self.oidc_client.id)
        self.assertEqual(
            change.input, {"product": self.product.pk, "level": PROPOSED_LEVEL}
        )
        self.assertEqual(change.input_ids, {"product": self.product.pk})
        self.assertEqual(change.target_id, "")
        self.assertEqual(len(change.expected_state), 64)

    def test_only_the_fields_the_action_names_are_kept(self) -> None:
        change = self._proposal(
            product=self.product.pk, level=PROPOSED_LEVEL, role="owner"
        )

        self.assertEqual(set(change.input), {"product", "level"})

    def test_it_expires_after_the_stores_setting(self) -> None:
        Setting.objects.update_or_create(
            name="AGENT_PROPOSAL_TTL_MINUTES",
            defaults={"value_type": Setting.TYPE_INT, "value_int": TTL_MINUTES},
        )
        before = timezone.now()

        change = self._proposal()

        self.assertGreaterEqual(
            change.expires_at, before + timedelta(minutes=TTL_MINUTES)
        )
        self.assertLessEqual(
            change.expires_at,
            timezone.now() + timedelta(minutes=TTL_MINUTES),
        )

    def test_invalid_input_proposes_nothing(self) -> None:
        response = self._propose(product=self.product.pk, level=-1)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AgentChange.objects.exists())

    def test_a_scope_not_granted_proposes_nothing(self) -> None:
        self._bearer(self.owner, OTHER_SCOPES)

        response = self._propose()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "scope_not_granted")
        self.assertFalse(AgentChange.objects.exists())

    def test_a_role_without_the_permission_proposes_nothing(self) -> None:
        self._bearer(self._member(TenantMembershipRole.STAFF))

        response = self._propose()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(AgentChange.objects.exists())

    def test_a_tier_a_action_still_runs_at_once(self) -> None:
        response = self._propose(SET_ALERT_LEVEL.name)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._level(), PROPOSED_LEVEL)
        self.assertEqual(AgentChange.objects.get().state, ChangeState.APPLIED)

    def test_the_catalogue_offers_the_proposed_action_with_its_tier(
        self,
    ) -> None:
        response = self.client.get(reverse("agent-staff-actions"))

        tiers = {row["name"]: row["tier"] for row in response.data["actions"]}
        self.assertEqual(tiers[SET_ALERT_LEVEL_LIVE.name], Tier.B)

    def test_proposals_share_the_write_budget(self) -> None:
        with (
            mock.patch.object(
                StaffAgentWriteThrottle, "rate", "1/minute", create=True
            ),
            mock.patch.object(
                StaffAgentWriteThrottle,
                "cache",
                LocMemCache(f"proposal-throttle-{uuid4()}", {}),
                create=True,
            ),
        ):
            statuses = [self._propose().status_code for _ in range(2)]

        self.assertEqual(
            statuses,
            [status.HTTP_202_ACCEPTED, status.HTTP_429_TOO_MANY_REQUESTS],
        )
        self.assertEqual(AgentChange.objects.count(), 1)


class ConfirmTests(ProposalTestCase):
    def test_confirming_applies_the_change(self) -> None:
        change = self._proposal()

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["state"], ChangeState.APPLIED)
        self.assertEqual(response.data["action"], SET_ALERT_LEVEL_LIVE.name)
        self.assertEqual(
            response.data["result"]["low_stock_threshold"], PROPOSED_LEVEL
        )
        self.assertEqual(str(change.pk), str(response.data["change"]))
        self.assertEqual(self._level(), PROPOSED_LEVEL)

    def test_the_record_keeps_ids_and_drops_the_input(self) -> None:
        change = self._proposal()

        self._confirm(change)

        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.APPLIED)
        self.assertIsNone(change.input)
        self.assertEqual(change.input_ids, {"product": self.product.pk})
        self.assertEqual(change.target_type, "product.Product")
        self.assertEqual(change.target_id, str(self.product.pk))
        self.assertEqual(change.decided_by_id, self.owner.pk)
        self.assertIsNotNone(change.decided_at)

    def test_it_cannot_be_applied_twice(self) -> None:
        change = self._proposal()
        self._confirm(change)
        Product.objects.filter(pk=self.product.pk).update(
            low_stock_threshold=LATER_LEVEL
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "proposal_applied")
        self.assertEqual(self._level(), LATER_LEVEL)

    def test_a_declined_proposal_is_not_applied(self) -> None:
        change = self._proposal()
        AgentChange.objects.filter(pk=change.pk).update(
            state=ChangeState.DECLINED, input=None
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "proposal_declined")
        self.assertEqual(self._level(), START_LEVEL)

    def test_an_overdue_proposal_is_expired_not_applied(self) -> None:
        change = self._proposal()
        AgentChange.objects.filter(pk=change.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "proposal_expired")
        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.EXPIRED)
        self.assertIsNone(change.input)
        self.assertEqual(
            self._confirm(change).json()["code"], "proposal_expired"
        )

    def test_a_value_changed_since_is_refused_never_overwritten(self) -> None:
        change = self._proposal()
        Product.objects.filter(pk=self.product.pk).update(
            low_stock_threshold=LATER_LEVEL
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "proposal_stale")
        self.assertEqual(self._level(), LATER_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_a_role_lost_since_is_refused(self) -> None:
        # A store always keeps an owner: the one who stays is another.
        self._member(TenantMembershipRole.OWNER)
        change = self._proposal()
        UserTenantMembership.objects.filter(user=self.owner).update(
            role=TenantMembershipRole.STAFF
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_a_token_without_the_scope_is_refused(self) -> None:
        change = self._proposal()
        self._bearer(self.owner, OTHER_SCOPES)

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "scope_not_granted")
        self.assertEqual(self._level(), START_LEVEL)

    def test_another_team_member_finds_no_such_proposal(self) -> None:
        change = self._proposal()
        self._bearer(self._member(TenantMembershipRole.OWNER))

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_proposal")
        self.assertEqual(self._level(), START_LEVEL)

    def test_another_ai_app_of_the_same_person_finds_none(self) -> None:
        change = self._proposal()
        other_app = Client.objects.create(name="Another AI app")
        other_app.set_scopes(list(STAFF_CLIENT_SCOPES))
        other_app.save()
        self.oidc_client = other_app
        self._bearer(self.owner)

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self._level(), START_LEVEL)

    def test_an_unknown_id_is_not_found(self) -> None:
        response = self._confirm(str(uuid4()))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_proposal")

    def test_a_proposal_whose_action_is_gone_is_refused(self) -> None:
        change = self._proposal()
        self.enterContext(
            mock.patch(
                "agent.actions.proposals.REGISTRY", Registry([SET_ALERT_LEVEL])
            )
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_action")

    def test_input_that_no_longer_validates_is_refused(self) -> None:
        change = self._proposal()
        AgentChange.objects.filter(pk=change.pk).update(
            input={"product": self.product.pk, "level": -5}
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._level(), START_LEVEL)

    def test_a_service_error_leaves_the_proposal_waiting(self) -> None:
        change = self._proposal(
            FAILING.name, product=self.product.pk, level=PROPOSED_LEVEL
        )

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "revision_conflict")
        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)
        self.assertIsNotNone(change.input)

    def test_a_store_feature_switched_off_since_is_refused(self) -> None:
        switch_store_settings(NEWSLETTER_ENABLED=True)
        change = self._proposal(
            GATED.name, product=self.product.pk, level=PROPOSED_LEVEL
        )
        switch_store_settings(NEWSLETTER_ENABLED=False)

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self._level(), START_LEVEL)

    def test_a_store_that_turned_ai_access_off_serves_nothing(self) -> None:
        change = self._proposal()
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self._level(), START_LEVEL)

    def test_it_needs_a_staff_token(self) -> None:
        change = self._proposal()
        self.client.credentials()

        response = self._confirm(change)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_a_confirmation_is_refused_while_redis_is_down(self) -> None:
        change = self._proposal()

        with (
            mock.patch.object(
                StaffAgentWriteThrottle, "rate", "30/minute", create=True
            ),
            mock.patch.object(
                StaffAgentWriteThrottle, "cache", stopped_cache(), create=True
            ),
        ):
            response = self._confirm(change)

        self.assertEqual(
            response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
        )
        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_the_catalogue_version_does_not_change_with_a_proposal(
        self,
    ) -> None:
        before = self.client.get(reverse("agent-staff-actions")).data

        self._proposal()
        after = self.client.get(reverse("agent-staff-actions")).data

        self.assertEqual(before["version"], after["version"])
        self.assertIn(TEST_SCOPE, {row["scope"] for row in after["actions"]})
