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
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Protocol, runtime_checkable
from unittest import mock
from uuid import uuid4

from allauth.idp.oidc.models import Client
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from extra_settings.models import Setting
from rest_framework import serializers, status
from rest_framework.exceptions import (
    NotFound,
    PermissionDenied,
    ValidationError,
)

from agent.actions import proposals
from agent.actions.registry import Registry
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.staff import STAFF_CLIENT_SCOPES
from agent.throttles import StaffAgentWriteThrottle
from product.models.product import Product
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from tests.utils.agent_actions import (
    NOTE_MAX_LENGTH,
    SET_ALERT_LEVEL,
    SET_ALERT_LEVEL_LIVE,
    SetAlertLevelInputSerializer,
    alert_level_now,
    declared,
)
from tests.utils.agent_proposals import (
    FAILING,
    GATED,
    LATER_LEVEL,
    OTHER_SCOPES,
    OWNER_ONLY,
    PROPOSED_LEVEL,
    START_LEVEL,
    Conflict,
    ProposalTestCase,
)
from tests.utils.staff import stamp_platform_identity
from tests.utils.store_settings import switch_store_settings


@runtime_checkable
class _FieldsRecord(Protocol):
    fields: dict[str, object]


TTL_MINUTES = 15


class OptionalNoteSerializer(SetAlertLevelInputSerializer):
    note = serializers.CharField(
        allow_null=True, required=False, max_length=NOTE_MAX_LENGTH
    )


def _level_and_fields(data: dict[str, Any]) -> dict[str, Any]:
    """What a partial update would overwrite: the level, and which fields
    it was given."""
    product = Product.objects.select_for_update().get(pk=data["product"].pk)
    return {"level": product.low_stock_threshold, "fields": sorted(data)}


class BumpingSerializer(SetAlertLevelInputSerializer):
    """A validator that does not leave its own output as it is."""

    def validate_level(self, value: int) -> int:
        return value + 1


BUMPING = declared(
    name="set_level_bumped",
    tier=Tier.B,
    input_serializer=BumpingSerializer,
    current_state=alert_level_now,
)
#: The highest level the capped action takes; its validator then adds one.
CAPPED_LEVEL = 10


class CappedBumpingSerializer(SetAlertLevelInputSerializer):
    level = serializers.IntegerField(min_value=0, max_value=CAPPED_LEVEL)

    def validate_level(self, value: int) -> int:
        return value + 1


class FlooringSerializer(SetAlertLevelInputSerializer):
    """What a deploy might make of the level: never below ten."""

    def validate_level(self, value: int) -> int:
        return max(value, CAPPED_LEVEL)


CAPPED_BUMPING = declared(
    name="set_level_capped_bumped",
    tier=Tier.B,
    input_serializer=CappedBumpingSerializer,
    current_state=alert_level_now,
)
PARTIAL = declared(
    name="set_level_partially",
    tier=Tier.B,
    input_serializer=OptionalNoteSerializer,
    current_state=_level_and_fields,
)
WAITING_LIMIT = 2
OLD_CONFIRM_ROUTE = "/api/v1/agent/staff/proposals/{}/confirm"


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
        self._assert_admin_url(response.data["admin_url"], change)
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

    def test_a_refused_proposal_is_logged_as_failed(self) -> None:
        """One line, as for a proposal that went through: ids, the code and
        the time it took, never the input."""
        self._fill()

        with self.assertLogs("agent.actions.proposals", "WARNING") as logs:
            self._propose()

        [record] = logs.records
        assert isinstance(record, _FieldsRecord)
        fields = record.fields
        self.assertEqual(fields["outcome"], "failed")
        self.assertEqual(fields["code"], "too_many_proposals")
        self.assertEqual(fields["action"], SET_ALERT_LEVEL_LIVE.name)
        self.assertEqual(fields["staff_id"], self.owner.pk)
        self.assertEqual(fields["agent_client_id"], self.oidc_client.id)
        self.assertIn("duration_ms", fields)
        self.assertNotIn(str(PROPOSED_LEVEL), record.getMessage())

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

    def test_a_second_app_of_the_same_person_has_its_own_limit(self) -> None:
        self._fill()
        self.oidc_client = Client.objects.create(name="Another AI app")
        self.oidc_client.set_scopes(list(STAFF_CLIENT_SCOPES))
        self.oidc_client.save()
        self._bearer(self.owner)

        self.assertEqual(self._propose().status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(self._propose().status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(self._propose().status_code, status.HTTP_409_CONFLICT)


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
        self._assert_admin_url(response.data["admin_url"], change)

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

        response = self._get(change)

        change.refresh_from_db()
        self.assertEqual(response.data["state"], ChangeState.EXPIRED)
        self.assertEqual(
            parse_datetime(response.data["decided_at"]), change.expires_at
        )
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_a_change_applied_at_once_is_no_proposal(self) -> None:
        """A tier A change of the same person and app is a record, not a
        proposal: it has no expiry and nothing to decide."""
        self.assertEqual(
            self._propose(SET_ALERT_LEVEL.name).status_code,
            status.HTTP_200_OK,
        )
        applied = AgentChange.objects.get(tier=Tier.A)

        response = self._get(applied)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_proposal")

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
        # It ended when its time ran out, not when someone tried it.
        self.assertEqual(change.decided_at, change.expires_at)

    def test_applying_writes_the_record_once(self) -> None:
        change = self._proposal()

        with CaptureQueriesContext(connection) as queries:
            proposals.apply(change.pk, self.approver)

        updates = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].startswith('UPDATE "agent_agentchange"')
        ]
        self.assertEqual(len(updates), 1, updates)

    def test_an_input_that_validation_changes_again_is_never_stored(
        self,
    ) -> None:
        """What the person approves must be what is applied: an input that
        does not validate back to itself is a defect of its action, and
        nothing is proposed."""
        serializer = BUMPING.input_serializer(
            data={"product": self.product.pk, "level": PROPOSED_LEVEL}
        )
        serializer.is_valid(raise_exception=True)

        with self.assertRaisesMessage(ImproperlyConfigured, BUMPING.name):
            proposals.propose(self._app_user(), BUMPING, serializer)

        self.assertFalse(AgentChange.objects.exists())

    def test_an_input_its_own_second_validation_refuses_is_a_defect(
        self,
    ) -> None:
        """A valid request whose validated value its own field then refuses
        (10 becomes 11, above the field's maximum) is the action's fault,
        not the request's: no 400 pointing at a valid request."""
        serializer = CAPPED_BUMPING.input_serializer(
            data={"product": self.product.pk, "level": CAPPED_LEVEL}
        )
        serializer.is_valid(raise_exception=True)

        with self.assertRaisesMessage(
            ImproperlyConfigured, CAPPED_BUMPING.name
        ):
            proposals.propose(self._app_user(), CAPPED_BUMPING, serializer)

        self.assertFalse(AgentChange.objects.exists())

    def test_a_proposal_its_action_now_reads_otherwise_is_stale(self) -> None:
        """Deployed since, the action's input would apply another value
        than the one the person reads: refused, and left as it was."""
        change = self._proposal()
        flooring = replace(
            SET_ALERT_LEVEL_LIVE, input_serializer=FlooringSerializer
        )

        with (
            mock.patch(
                "agent.actions.proposals.REGISTRY", {flooring.name: flooring}
            ),
            self.assertRaises(proposals.ProposalStale),
        ):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(self._level(), START_LEVEL)
        stored = change.input
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)
        self.assertEqual(change.input, stored)

    def test_a_proposal_out_of_time_and_changed_since_is_expired(self) -> None:
        """Both happened while the rows were locked: it is expired, its
        input dropped, rather than left waiting as stale."""
        change = self._proposal()
        clock = [timezone.now()]

        def changed_and_late(data: dict[str, Any]) -> dict[str, Any]:
            clock[0] = change.expires_at + timedelta(seconds=1)
            return {"level": LATER_LEVEL}

        late = replace(SET_ALERT_LEVEL_LIVE, current_state=changed_and_late)
        with (
            mock.patch("agent.actions.proposals.REGISTRY", {late.name: late}),
            mock.patch(
                "agent.actions.proposals.timezone",
                SimpleNamespace(now=lambda: clock[0]),
            ),
            self.assertRaises(proposals.ProposalNotOpen) as raised,
        ):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_expired")
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.EXPIRED)
        self.assertIsNone(change.input)

    def test_a_proposal_that_expires_while_its_target_is_locked_is_expired(
        self,
    ) -> None:
        """The time spent waiting for the rows the change would overwrite
        counts: past its expiry by then, it is marked expired, its input
        dropped, and nothing is run."""
        change = self._proposal()
        clock = [timezone.now()]

        def locked_past_the_expiry(data: dict[str, Any]) -> dict[str, Any]:
            clock[0] = change.expires_at + timedelta(seconds=1)
            return alert_level_now(data)

        slow = replace(
            SET_ALERT_LEVEL_LIVE, current_state=locked_past_the_expiry
        )
        with (
            mock.patch("agent.actions.proposals.REGISTRY", {slow.name: slow}),
            # The clock proposals reads; the rest of the apply keeps time.
            mock.patch(
                "agent.actions.proposals.timezone",
                SimpleNamespace(now=lambda: clock[0]),
            ),
            self.assertRaises(proposals.ProposalNotOpen) as raised,
        ):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_expired")
        self.assertEqual(self._level(), START_LEVEL)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.EXPIRED)
        self.assertIsNone(change.input)
        self.assertEqual(change.decided_at, change.expires_at)

    def test_propose_and_apply_read_the_same_input(self) -> None:
        """What the proposal stores is what both its digest and the apply
        are taken from. The action here is one the registry refuses since
        (an optional nullable field left out reads back as null), declared
        past it to show the two cannot drift apart."""
        serializer = PARTIAL.input_serializer(
            data={"product": self.product.pk, "level": PROPOSED_LEVEL}
        )
        serializer.is_valid(raise_exception=True)

        with mock.patch(
            "agent.actions.proposals.REGISTRY", {PARTIAL.name: PARTIAL}
        ):
            change = proposals.propose(self._app_user(), PARTIAL, serializer)
            proposals.apply(change.pk, self.approver)

        self.assertEqual(self._level(), PROPOSED_LEVEL)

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

        with self.assertRaises(PermissionDenied) as raised:
            proposals.apply(change.pk, approver)

        self.assertEqual(raised.exception.get_codes(), "permission_denied")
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
