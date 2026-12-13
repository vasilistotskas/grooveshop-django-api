"""``agent.actions.proposals``: the expiry sweep, the digest of a state, the
TTL setting's validator and what a decided proposal keeps."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import import_string

from agent.actions import proposals
from agent.actions.proposals import (
    MAX_PROPOSAL_TTL_MINUTES,
    MIN_PROPOSAL_TTL_MINUTES,
    ProposalNotOpen,
    validate_proposal_ttl_minutes_setting,
)
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.tasks import expire_agent_proposals
from tests.utils.agent_actions import SET_ALERT_LEVEL_LIVE
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_change() -> Callable[..., AgentChange]:
    """A waiting proposal of a real staff member, with *fields* changed."""
    staff = UserAccountFactory(is_staff=True)

    def make(**fields: Any) -> AgentChange:
        return AgentChange.objects.create(
            **{
                "action": SET_ALERT_LEVEL_LIVE.name,
                "tier": Tier.B,
                "state": ChangeState.PROPOSED,
                "staff_id": staff.pk,
                "agent_client": "Claude",
                "agent_client_id": "client-a",
                "input": {"level": 1},
                "expires_at": timezone.now() + timedelta(minutes=30),
                **fields,
            }
        )

    return make


class TestExpirySweep:
    def test_an_overdue_proposal_expires_and_drops_its_input(self, make_change):
        overdue = make_change(expires_at=timezone.now() - timedelta(seconds=1))

        result = expire_agent_proposals()

        assert result == {"expired": 1}
        overdue.refresh_from_db()
        assert overdue.state == ChangeState.EXPIRED
        assert overdue.input is None
        # It ended when its time ran out, not when the sweep came by.
        assert overdue.decided_at == overdue.expires_at
        assert overdue.decided_by_id is None

    def test_a_proposal_with_time_left_waits(self, make_change):
        waiting = make_change()

        assert expire_agent_proposals() == {"expired": 0}
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert waiting.input == {"level": 1}

    @pytest.mark.parametrize(
        "state", [ChangeState.APPLIED, ChangeState.DECLINED]
    )
    def test_a_decided_one_is_left_as_it_was(self, make_change, state):
        decided = make_change(
            state=state,
            input=None,
            expires_at=timezone.now() - timedelta(days=1),
        )

        assert expire_agent_proposals() == {"expired": 0}
        decided.refresh_from_db()
        assert decided.state == state

    def test_an_expired_proposal_cannot_be_declined_into_another_state(
        self, make_change
    ):
        overdue = make_change(expires_at=timezone.now() - timedelta(seconds=1))

        with pytest.raises(ProposalNotOpen) as raised:
            proposals.decline(overdue.pk, user=None)

        assert raised.value.get_codes() == "proposal_expired"
        overdue.refresh_from_db()
        assert overdue.state == ChangeState.EXPIRED


class TestStatus:
    def test_one_reading_of_the_clock_decides_state_and_end(self, make_change):
        """A read a microsecond before the expiry reports a waiting
        proposal, never a waiting one that has already ended."""
        change = make_change()
        just_before = change.expires_at - timedelta(microseconds=1)

        readings = iter([just_before, change.expires_at])
        with patch(
            "agent.models.timezone",
            SimpleNamespace(now=lambda: next(readings)),
        ):
            state = change.effective_status
            again = change.effective_status

        assert state == again == (ChangeState.PROPOSED, None)

    def test_at_its_expiry_it_reads_expired_and_ended_then(self, make_change):
        change = make_change()

        with patch(
            "agent.models.timezone",
            SimpleNamespace(now=lambda: change.expires_at),
        ):
            status = change.effective_status

        assert status == (ChangeState.EXPIRED, change.expires_at)


class TestDecline:
    def test_a_declined_proposal_cannot_be_declined_again(self, make_change):
        change = make_change(state=ChangeState.DECLINED, input=None)

        with pytest.raises(ProposalNotOpen) as raised:
            proposals.decline(change.pk, user=None)

        assert raised.value.get_codes() == "proposal_declined"


def _digest(state: dict[str, Any]) -> str:
    action = replace(SET_ALERT_LEVEL_LIVE, current_state=lambda data: state)
    return proposals.state_digest(action, {})


class TestDigest:
    def test_the_same_state_has_the_same_digest(self):
        state = {"price": Decimal("9.90"), "active": True}

        assert _digest(state) == _digest(dict(state))

    def test_another_value_is_another_digest(self):
        assert _digest({"price": Decimal("9.90")}) != _digest(
            {"price": Decimal("9.91")}
        )

    def test_the_order_of_keys_does_not_matter(self):
        assert _digest({"a": 1, "b": 2}) == _digest({"b": 2, "a": 1})

    @pytest.mark.parametrize(
        ("earlier", "later"),
        [
            (
                datetime(2026, 12, 13, 10, 0, 0, 123100, tzinfo=UTC),
                datetime(2026, 12, 13, 10, 0, 0, 123900, tzinfo=UTC),
            ),
            (time(10, 0, 0, 123100), time(10, 0, 0, 123900)),
        ],
    )
    def test_a_time_differs_to_the_microsecond(self, earlier, later):
        """Django's JSON encoder cuts a time to the millisecond; a change
        within one must still move the digest."""
        assert _digest({"at": earlier}) != _digest({"at": later})
        assert _digest({"at": earlier}) == _digest({"at": earlier})


class TestTtlSetting:
    @pytest.mark.parametrize(
        "value", [MIN_PROPOSAL_TTL_MINUTES, 60, 1440, MAX_PROPOSAL_TTL_MINUTES]
    )
    def test_a_time_a_person_can_answer_in_is_accepted(self, value):
        assert validate_proposal_ttl_minutes_setting(value) is True

    def test_the_longest_wait_is_a_week(self):
        assert MAX_PROPOSAL_TTL_MINUTES == 7 * 24 * 60

    @pytest.mark.parametrize(
        "value",
        [
            MIN_PROPOSAL_TTL_MINUTES - 1,
            MAX_PROPOSAL_TTL_MINUTES + 1,
            0,
            -5,
            True,
            "60",
            1.5,
            None,
        ],
    )
    def test_anything_else_is_refused(self, value):
        assert validate_proposal_ttl_minutes_setting(value) is False

    @staticmethod
    def _declared() -> dict[str, Any]:
        return next(
            row
            for row in settings.EXTRA_SETTINGS_DEFAULTS
            if row["name"] == "AGENT_PROPOSAL_TTL_MINUTES"
        )

    def test_its_description_states_both_bounds(self):
        description = self._declared()["description"]

        assert f"From {MIN_PROPOSAL_TTL_MINUTES}," in description
        assert f"to {MAX_PROPOSAL_TTL_MINUTES} (a week)" in description

    def test_the_declared_default_is_valid_and_its_validator_imports(self):
        declared = self._declared()

        assert validate_proposal_ttl_minutes_setting(declared["value"])
        assert (
            import_string(declared["validator"])
            is validate_proposal_ttl_minutes_setting
        )
