"""A tier B action is proposed, never run on the AI app's word: ``POST
/api/v1/agent/staff/actions/<name>`` answers 202 and records it, the AI app
reads how it stands with ``GET /api/v1/agent/staff/proposals/<id>``, and
only the person decides it, in their own signed-in admin
(``proposals.apply``, whose every refusal is tested here: a decided or
overdue proposal, a permission lost since, a state that moved on, a store
feature switched off).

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

from allauth.idp.oidc.models import Client, Token
from django.core.cache.backends.locmem import LocMemCache
from django.test import override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from extra_settings.models import Setting
from rest_framework import status
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)

from agent.actions import proposals
from agent.actions.registry import Registry
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.staff import STAFF_CLIENT_SCOPES, STAFF_SCOPE_PERMISSIONS
from agent.throttles import StaffAgentWriteThrottle
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.auth_backends import AGENT_CLIENT_ATTR, AGENT_CLIENT_ID_ATTR
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from tests.utils.agent_actions import (
    OWNER_ONLY_PERMISSION,
    SET_ALERT_LEVEL,
    SET_ALERT_LEVEL_LIVE,
    alert_level_now,
    declared,
    with_test_scope,
)
from tests.utils.staff import stamp_platform_identity
from tests.utils.staff_agent import StaffAgentTestCase, issue_token
from tests.utils.store_settings import switch_store_settings

START_LEVEL = 1
PROPOSED_LEVEL = 7
LATER_LEVEL = 3
TTL_MINUTES = 15
WAITING_LIMIT = 2
OTHER_SCOPES = list(STAFF_SCOPE_PERMISSIONS)
OLD_CONFIRM_ROUTE = "/api/v1/agent/staff/proposals/{}/confirm"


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
OWNER_ONLY = declared(
    name="set_level_as_owner",
    tier=Tier.B,
    current_state=alert_level_now,
    permission=OWNER_ONLY_PERMISSION,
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
            [SET_ALERT_LEVEL, SET_ALERT_LEVEL_LIVE, FAILING, GATED, OWNER_ONLY]
        )
        for module in (
            "agent.actions.views",
            "agent.actions.proposals",
            "agent.staff_views",
        ):
            self.enterContext(mock.patch(f"{module}.REGISTRY", self.actions))
        self.product = ProductFactory.create(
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

    def test_only_the_validated_input_is_kept(self) -> None:
        """What the person reads is what will be applied: a key the
        serializer does not name, at any depth, is not stored."""
        change = self._proposal(
            product=self.product.pk,
            level=PROPOSED_LEVEL,
            role="owner",
            alert_window={
                "starts_at": "2030-01-01T10:00:00Z",
                "reason_code": "season",
                "is_staff": True,
            },
        )

        self.assertEqual(
            set(change.input), {"product", "level", "alert_window"}
        )
        self.assertEqual(
            set(change.input["alert_window"]), {"starts_at", "reason_code"}
        )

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

    def test_a_tier_a_action_is_never_proposed(self) -> None:
        """A draft or a read answers directly; nothing can turn it into a
        proposal, here or through a stored row."""
        serializer = SET_ALERT_LEVEL.input_serializer(
            data={"product": self.product.pk, "level": PROPOSED_LEVEL}
        )
        serializer.is_valid(raise_exception=True)

        with self.assertRaises(ValueError):
            proposals.propose(self.owner, SET_ALERT_LEVEL, serializer)

        self.assertFalse(AgentChange.objects.exists())

    def test_the_read_route_neither_runs_nor_proposes_a_write(self) -> None:
        response = self.client.post(
            reverse(
                "agent-staff-action-read", args=[SET_ALERT_LEVEL_LIVE.name]
            ),
            data=json.dumps(
                {"product": self.product.pk, "level": PROPOSED_LEVEL}
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_action")
        self.assertEqual(self._level(), START_LEVEL)
        self.assertFalse(AgentChange.objects.exists())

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


@override_settings(STAFF_AGENT_WAITING_PROPOSALS_LIMIT=WAITING_LIMIT)
class WaitingLimitTests(ProposalTestCase):
    """An AI app cannot pile up proposals for its person: past the limit
    it is refused until some are decided or expire."""

    def _fill(self) -> list[AgentChange]:
        return [self._proposal() for _ in range(WAITING_LIMIT)]

    def test_past_the_limit_nothing_is_proposed(self) -> None:
        self._fill()

        response = self._propose()

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "too_many_proposals")
        self.assertEqual(AgentChange.objects.count(), WAITING_LIMIT)

    def test_a_decided_proposal_frees_its_place(self) -> None:
        first, *_rest = self._fill()
        proposals.decline(first.pk, stamp_platform_identity(self.owner))

        self.assertEqual(self._propose().status_code, status.HTTP_202_ACCEPTED)

    def test_an_overdue_proposal_frees_its_place(self) -> None:
        first, *_rest = self._fill()
        AgentChange.objects.filter(pk=first.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        self.assertEqual(self._propose().status_code, status.HTTP_202_ACCEPTED)

    def test_the_limit_is_per_person_and_app(self) -> None:
        self._fill()
        self._bearer(self._member(TenantMembershipRole.OWNER))

        self.assertEqual(self._propose().status_code, status.HTTP_202_ACCEPTED)


class ReadProposalTests(ProposalTestCase):
    """The AI app reads how its proposal stands; it cannot decide it."""

    def _get(self, change: AgentChange | str):
        pk = change.pk if isinstance(change, AgentChange) else change
        return self.client.get(reverse("agent-staff-proposal", args=[pk]))

    def test_a_waiting_proposal_reports_itself(self) -> None:
        change = self._proposal()

        response = self._get(change)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["state"], ChangeState.PROPOSED)
        self.assertEqual(response.data["action"], SET_ALERT_LEVEL_LIVE.name)
        self.assertEqual(str(response.data["change"]), str(change.pk))
        self.assertIsNone(response.data["decided_at"])
        self.assertTrue(
            response.data["admin_url"].endswith(
                f"/admin/agent/agentchange/{change.pk}/change/"
            )
        )

    def test_it_reports_how_it_ended(self) -> None:
        change = self._proposal()
        approver = stamp_platform_identity(self.owner)
        proposals.apply(change.pk, approver)

        response = self._get(change)

        self.assertEqual(response.data["state"], ChangeState.APPLIED)
        self.assertIsNotNone(response.data["decided_at"])

    def test_an_overdue_proposal_reads_as_expired_before_the_sweep(
        self,
    ) -> None:
        change = self._proposal()
        AgentChange.objects.filter(pk=change.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        self.assertEqual(self._get(change).data["state"], ChangeState.EXPIRED)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_another_team_member_finds_no_such_proposal(self) -> None:
        change = self._proposal()
        self._bearer(self._member(TenantMembershipRole.OWNER))

        response = self._get(change)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_proposal")

    def test_another_ai_app_of_the_same_person_finds_none(self) -> None:
        change = self._proposal()
        other_app = Client.objects.create(name="Another AI app")
        other_app.set_scopes(list(STAFF_CLIENT_SCOPES))
        other_app.save()
        self.oidc_client = other_app
        self._bearer(self.owner)

        self.assertEqual(
            self._get(change).status_code, status.HTTP_404_NOT_FOUND
        )

    def test_an_unknown_id_is_not_found(self) -> None:
        response = self._get(str(uuid4()))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_proposal")

    def test_a_store_that_turned_ai_access_off_serves_nothing(self) -> None:
        change = self._proposal()
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)

        self.assertEqual(
            self._get(change).status_code, status.HTTP_404_NOT_FOUND
        )

    def test_it_needs_a_staff_token(self) -> None:
        change = self._proposal()
        self.client.credentials()

        self.assertEqual(
            self._get(change).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_the_read_changes_nothing(self) -> None:
        change = self._proposal()

        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client, method)(
                reverse("agent-staff-proposal", args=[change.pk])
            )
            self.assertEqual(
                response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED
            )

        self.assertEqual(self._level(), START_LEVEL)

    def test_no_token_can_apply_a_proposal(self) -> None:
        """A person decides it in their own admin session: there is no
        route a token reaches that applies, confirms or declines."""
        change = self._proposal()

        with self.assertRaises(NoReverseMatch):
            reverse("agent-staff-proposal-confirm", args=[change.pk])
        for method in ("post", "put", "patch"):
            response = getattr(self.client, method)(
                OLD_CONFIRM_ROUTE.format(change.pk)
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)


class ApplyTests(ProposalTestCase):
    """``proposals.apply``: what the person's confirmation in the admin
    runs, refusal by refusal."""

    def setUp(self) -> None:
        super().setUp()
        # A second owner, so the first can be moved down a role.
        self.other_owner = self._member(TenantMembershipRole.OWNER)
        self.approver = stamp_platform_identity(self.owner)

    def _assert_waiting(self, change: AgentChange) -> None:
        """Refused, and nothing changed: the proposal still waits."""
        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)
        self.assertIsNotNone(change.input)

    def test_applying_makes_the_change(self) -> None:
        change = self._proposal()

        applied, action, target = proposals.apply(change.pk, self.approver)

        self.assertEqual(action, SET_ALERT_LEVEL_LIVE)
        self.assertEqual(target.pk, self.product.pk)
        self.assertEqual(applied.state, ChangeState.APPLIED)
        self.assertEqual(self._level(), PROPOSED_LEVEL)

    def test_the_record_keeps_ids_and_drops_the_input(self) -> None:
        change = self._proposal()

        proposals.apply(change.pk, self.approver)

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
        proposals.apply(change.pk, self.approver)
        Product.objects.filter(pk=self.product.pk).update(
            low_stock_threshold=LATER_LEVEL
        )

        with self.assertRaises(proposals.ProposalNotOpen) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_applied")
        self.assertEqual(self._level(), LATER_LEVEL)

    def test_a_declined_proposal_is_not_applied(self) -> None:
        change = self._proposal()
        proposals.decline(change.pk, self.approver)

        with self.assertRaises(proposals.ProposalNotOpen) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_declined")
        self.assertEqual(self._level(), START_LEVEL)

    def test_an_overdue_proposal_is_expired_not_applied(self) -> None:
        change = self._proposal()
        AgentChange.objects.filter(pk=change.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        with self.assertRaises(proposals.ProposalNotOpen) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_expired")
        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.EXPIRED)
        self.assertIsNone(change.input)

    def test_a_value_changed_since_is_refused_never_overwritten(self) -> None:
        change = self._proposal()
        Product.objects.filter(pk=self.product.pk).update(
            low_stock_threshold=LATER_LEVEL
        )

        with self.assertRaises(proposals.ProposalStale):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(self._level(), LATER_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_a_person_without_the_permission_is_refused(self) -> None:
        """The owner's AI app proposed it; the permission is read for the
        person who confirms, and an admin does not hold the owner's."""
        change = self._proposal(
            OWNER_ONLY.name, product=self.product.pk, level=PROPOSED_LEVEL
        )
        UserTenantMembership.objects.filter(user=self.owner).update(
            role=TenantMembershipRole.ADMIN
        )
        # The role is read afresh: no permission cached on this object.
        approver = stamp_platform_identity(
            type(self.owner).objects.get(pk=self.owner.pk)
        )

        with self.assertRaises(PermissionDenied):
            proposals.apply(change.pk, approver)

        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_an_action_that_is_gone_is_refused(self) -> None:
        change = self._proposal()
        self.enterContext(
            mock.patch(
                "agent.actions.proposals.REGISTRY", Registry([SET_ALERT_LEVEL])
            )
        )

        with self.assertRaises(NotFound) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "unknown_action")

    def test_a_stored_row_naming_a_tier_a_action_is_never_applied(
        self,
    ) -> None:
        """Only a tier B or C action can be a proposal: a draft (or a read)
        a row happens to name has no confirmation to give."""
        change = AgentChange.objects.create(
            action=SET_ALERT_LEVEL.name,
            tier=Tier.A,
            state=ChangeState.PROPOSED,
            staff_id=self.owner.pk,
            agent_client="App",
            agent_client_id="app",
            input={"product": self.product.pk, "level": PROPOSED_LEVEL},
            expires_at=timezone.now() + timedelta(minutes=30),
        )

        with self.assertRaises(NotFound):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(self._level(), START_LEVEL)

    def test_input_that_no_longer_validates_is_refused(self) -> None:
        change = self._proposal()
        AgentChange.objects.filter(pk=change.pk).update(
            input={"product": self.product.pk, "level": -5}
        )

        with self.assertRaises(ValidationError):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(self._level(), START_LEVEL)

    def test_a_service_error_leaves_the_proposal_waiting(self) -> None:
        change = self._proposal(
            FAILING.name, product=self.product.pk, level=PROPOSED_LEVEL
        )

        with self.assertRaises(Conflict):
            proposals.apply(change.pk, self.approver)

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

        with self.assertRaises(NotFound):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(self._level(), START_LEVEL)

    def test_ai_access_switched_off_since_is_refused(self) -> None:
        """The store's switch for its team's AI apps stops what they
        asked for, as it stops the apps themselves."""
        change = self._proposal()
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)

        with self.assertRaises(NotFound):
            proposals.apply(change.pk, self.approver)

        self._assert_waiting(change)


class ProposerTests(ProposalTestCase):
    """What the proposer's AI app could no longer do is not applied on
    another person's confirmation: the proposer is checked again as their
    app's token would be."""

    def setUp(self) -> None:
        super().setUp()
        self.change = self._proposal()
        self.approver = stamp_platform_identity(
            self._member(TenantMembershipRole.OWNER)
        )

    def _assert_refused(self) -> None:
        with self.assertRaises(PermissionDenied) as raised:
            proposals.apply(self.change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposer_not_allowed")
        self.assertEqual(self._level(), START_LEVEL)
        self.change.refresh_from_db()
        self.assertEqual(self.change.state, ChangeState.PROPOSED)

    def test_a_proposer_still_on_the_team_is_applied(self) -> None:
        proposals.apply(self.change.pk, self.approver)

        self.assertEqual(self._level(), PROPOSED_LEVEL)

    def test_a_proposer_removed_from_the_team_is_refused(self) -> None:
        UserTenantMembership.objects.filter(
            user=self.owner, tenant=self.tenant
        ).update(is_active=False)

        self._assert_refused()

    def test_a_proposer_whose_role_lost_the_permission_is_refused(
        self,
    ) -> None:
        UserTenantMembership.objects.filter(
            user=self.owner, tenant=self.tenant
        ).update(role=TenantMembershipRole.STAFF)

        self._assert_refused()

    def test_a_proposer_no_longer_staff_is_refused(self) -> None:
        type(self.owner).objects.filter(pk=self.owner.pk).update(is_staff=False)

        self._assert_refused()

    def test_a_proposer_whose_account_is_gone_is_refused(self) -> None:
        AgentChange.objects.filter(pk=self.change.pk).update(
            staff_id=self.owner.pk + 10_000
        )

        self._assert_refused()


class AppConnectionTests(ProposalTestCase):
    """Disconnecting an AI app stops what it asked for: a proposal is
    applied only while the app still holds a live token from its person
    for this store."""

    def setUp(self) -> None:
        super().setUp()
        self.change = self._proposal()
        self.approver = stamp_platform_identity(
            self._member(TenantMembershipRole.OWNER)
        )

    def _disconnect(self) -> None:
        Token.objects.filter(user=self.owner, client=self.oidc_client).delete()

    def _assert_refused(self) -> None:
        with self.assertRaises(PermissionDenied) as raised:
            proposals.apply(self.change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "app_not_connected")
        self.assertEqual(self._level(), START_LEVEL)
        self.change.refresh_from_db()
        self.assertEqual(self.change.state, ChangeState.PROPOSED)

    def test_a_connected_app_is_applied(self) -> None:
        proposals.apply(self.change.pk, self.approver)

        self.assertEqual(self._level(), PROPOSED_LEVEL)

    def test_a_refresh_token_keeps_it_connected(self) -> None:
        self._disconnect()
        issue_token(
            self.oidc_client,
            self.owner,
            OTHER_SCOPES,
            token_type=Token.Type.REFRESH_TOKEN,
        )

        proposals.apply(self.change.pk, self.approver)

        self.assertEqual(self._level(), PROPOSED_LEVEL)

    def test_a_disconnected_app_is_refused(self) -> None:
        self._disconnect()

        self._assert_refused()

    def test_an_expired_token_is_refused(self) -> None:
        Token.objects.filter(user=self.owner, client=self.oidc_client).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        self._assert_refused()

    def test_a_token_for_another_store_is_refused(self) -> None:
        self._disconnect()
        issue_token(
            self.oidc_client,
            self.owner,
            OTHER_SCOPES,
            resources=("https://other-staff.example/mcp/admin",),
        )

        self._assert_refused()

    def test_another_apps_token_is_refused(self) -> None:
        self._disconnect()
        other_app = Client.objects.create(name="Another AI app")
        issue_token(other_app, self.owner, OTHER_SCOPES)

        self._assert_refused()

    def test_a_token_of_another_person_is_refused(self) -> None:
        self._disconnect()
        issue_token(self.oidc_client, self.approver, OTHER_SCOPES)

        self._assert_refused()


class PersonOnlyTests(ProposalTestCase):
    """Only a person decides a proposal: an AI app's user is refused at
    the service, whatever route reached it."""

    def setUp(self) -> None:
        super().setUp()
        self.change = self._proposal()

    def _app_user(self) -> Any:
        user = type(self.owner).objects.get(pk=self.owner.pk)
        setattr(user, AGENT_CLIENT_ATTR, self.oidc_client.name)
        setattr(user, AGENT_CLIENT_ID_ATTR, self.oidc_client.id)
        return stamp_platform_identity(user)

    def _assert_still_waiting(self) -> None:
        self.assertEqual(self._level(), START_LEVEL)
        self.change.refresh_from_db()
        self.assertEqual(self.change.state, ChangeState.PROPOSED)

    def test_an_ai_app_cannot_apply(self) -> None:
        with self.assertRaises(PermissionDenied) as raised:
            proposals.apply(self.change.pk, self._app_user())

        self.assertEqual(raised.exception.get_codes(), "person_required")
        self._assert_still_waiting()

    def test_an_ai_app_cannot_decline(self) -> None:
        with self.assertRaises(PermissionDenied) as raised:
            proposals.decline(self.change.pk, self._app_user())

        self.assertEqual(raised.exception.get_codes(), "person_required")
        self._assert_still_waiting()

    def test_who_may_not_make_the_change_cannot_decline_it(self) -> None:
        change = self._proposal(
            OWNER_ONLY.name, product=self.product.pk, level=PROPOSED_LEVEL
        )
        admin = stamp_platform_identity(
            self._member(TenantMembershipRole.ADMIN)
        )

        with self.assertRaises(PermissionDenied):
            proposals.decline(change.pk, admin)

        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)
