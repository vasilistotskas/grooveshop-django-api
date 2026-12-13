"""Who and what ``proposals.apply`` checks again before it applies a
proposal: the proposer, as their AI app's token would be held on every
call, the app's connection to the store, and that a person, not an AI
app, decides it.
"""

from __future__ import annotations

from datetime import timedelta

from allauth.idp.oidc.models import Client, Token
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from agent.actions import proposals
from agent.enum import ChangeState
from agent.models import AgentChange
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from tests.utils.agent_actions import TEST_SCOPE
from tests.utils.agent_proposals import (
    OTHER_SCOPES,
    OWNER_ONLY,
    PROPOSED_LEVEL,
    START_LEVEL,
    ProposalTestCase,
)
from tests.utils.staff import stamp_platform_identity
from tests.utils.staff_agent import issue_token

#: What a token needs to keep its app's proposals: the actions' scope.
ACTION_SCOPES = [TEST_SCOPE]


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

    def _assert_refused(self, code: str = "app_not_connected") -> None:
        with self.assertRaises(PermissionDenied) as raised:
            proposals.apply(self.change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), code)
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
            ACTION_SCOPES,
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
            ACTION_SCOPES,
            resources=("https://other-staff.example/mcp/admin",),
        )

        self._assert_refused()

    def test_another_apps_token_is_refused(self) -> None:
        self._disconnect()
        other_app = Client.objects.create(name="Another AI app")
        issue_token(other_app, self.owner, ACTION_SCOPES)

        self._assert_refused()

    def test_a_token_without_the_actions_scope_is_refused(self) -> None:
        """Connected, but no longer allowed what it asked for: the person
        connected it again without the scope."""
        self._disconnect()
        issue_token(self.oidc_client, self.owner, OTHER_SCOPES)

        self._assert_refused("scope_not_granted")

    def test_a_token_of_another_person_is_refused(self) -> None:
        self._disconnect()
        issue_token(self.oidc_client, self.approver, ACTION_SCOPES)

        self._assert_refused()


class PersonOnlyTests(ProposalTestCase):
    """Only a person decides a proposal: an AI app's user is refused at
    the service, whatever route reached it."""

    def setUp(self) -> None:
        super().setUp()
        self.change = self._proposal()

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
