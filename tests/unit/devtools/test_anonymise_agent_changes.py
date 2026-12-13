"""The staging anonymiser's rule for ``agent.AgentChange``: a waiting
proposal keeps neither what the AI app asked for nor the digest of what it
would overwrite (a digest of a small value, a price or a status, can be
checked against a guess); a decided change, whose input is already gone,
keeps it gone."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from devtools.anonymise import rules
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

DIGEST = "a" * 64


def _change(**fields) -> AgentChange:
    return AgentChange.objects.create(
        **{
            "action": "set_level",
            "tier": Tier.B,
            "staff_id": UserAccountFactory(is_staff=True).pk,
            "agent_client": "AI app",
            "agent_client_id": "app",
            "expected_state": DIGEST,
            **fields,
        }
    )


def _scrub() -> None:
    """The rule's clear, as the engine runs it: one UPDATE of every row."""
    rule = rules.REGISTRY["agent.AgentChange"]
    assert isinstance(rule, rules.Scrub)
    assert rule.clear is not None
    AgentChange._base_manager.update(**rule.clear())


def test_a_waiting_proposal_loses_its_input_and_its_digest():
    waiting = _change(
        state=ChangeState.PROPOSED,
        input={"reply": "Dear Maria"},
        expires_at=timezone.now() + timedelta(minutes=30),
    )

    _scrub()

    waiting.refresh_from_db()
    assert waiting.input == {}
    assert waiting.expected_state == ""


def test_a_decided_change_keeps_no_input():
    decided = _change(
        state=ChangeState.APPLIED,
        input=None,
        expires_at=timezone.now() - timedelta(minutes=30),
    )

    _scrub()

    decided.refresh_from_db()
    assert decided.input is None
    assert decided.expected_state == ""
