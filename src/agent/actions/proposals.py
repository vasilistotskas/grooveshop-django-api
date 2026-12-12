"""Proposed changes: a tier B or C action waits for a person.

An action that changes what shoppers see (B) or reaches them (C) never
runs on the AI app's word. ``propose`` records it as an ``AgentChange``
in state ``proposed``, with the validated input, the digest of the state
it would change and an expiry (the store's ``AGENT_PROPOSAL_TTL_MINUTES``).
The person then decides it in their own signed-in admin, on the page of
the change: ``apply`` runs the action's service, ``decline`` drops it, or
it expires. The AI app can read how it ended (``GET
/api/v1/agent/staff/proposals/<id>``) but never decides it. Read
``docs/agent-actions.md``.

``apply`` runs inside one transaction with the row locked: it refuses a
proposal that was decided or expired, a store feature switched off since,
a person who does not hold the action's permission, an input that no
longer validates and a state that changed since the proposal (a value
changed since is refused, never overwritten), then runs the service. A
service error rolls the whole transaction back and leaves the proposal
waiting.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import timedelta
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Model
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from rest_framework import serializers, status
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
)
from rest_framework.utils.encoders import JSONEncoder

from agent.actions.registry import REGISTRY, UNKNOWN_ACTION, Action
from agent.actions.run import elapsed_ms, error_code, input_ids, log_fields
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from core import store_settings
from tenant import features
from tenant.staff_actors import agent_client, agent_client_id

logger = logging.getLogger(__name__)

#: A person has to be sent to the admin, sign in, read the proposal and
#: decide it: below this a proposal could expire before anyone can.
MIN_PROPOSAL_TTL_MINUTES = 10

_NOT_OPEN: dict[str, StrOrPromise] = {
    ChangeState.APPLIED: _("This change was already made."),
    ChangeState.DECLINED: _("This change was declined."),
    ChangeState.EXPIRED: _(
        "This change was not confirmed in time. Ask for it again."
    ),
}


class ProposalNotOpen(APIException):
    """The proposal was decided or expired: 409 with the code of its
    state (``proposal_applied``, ``proposal_declined``,
    ``proposal_expired``), so a client that lost an answer can tell."""

    status_code = status.HTTP_409_CONFLICT

    def __init__(self, state: str) -> None:
        super().__init__(_NOT_OPEN[state], f"proposal_{state}")


class ProposalStale(APIException):
    """What the change would overwrite is not what it was when proposed."""

    status_code = status.HTTP_409_CONFLICT
    default_code = "proposal_stale"
    default_detail = _(
        "This changed since it was proposed, so the change was not made. "
        "Ask for it again."
    )


def validate_proposal_ttl_minutes_setting(value: object) -> bool:
    """django-extra-settings validator for ``AGENT_PROPOSAL_TTL_MINUTES``."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= MIN_PROPOSAL_TTL_MINUTES
    )


def state_digest(action: Action, user: Any, data: dict[str, Any]) -> str:
    """The digest of what *action* would change, now.

    Only a tier B or C action has a ``current_state`` (the registry
    holds it to one). The digest, not the values, is kept: they may be
    text the store would not want repeated in a log of AI changes.
    """
    if action.current_state is None:
        raise ValueError(f"{action.name} has no current_state")
    canonical = json.dumps(
        action.current_state(user, data),
        cls=DjangoJSONEncoder,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def features_on(action: Action) -> bool:
    """Whether every store feature *action* needs is on for this store."""
    return all(features.feature_on(name) for name in action.features)


def propose(
    user: Any, action: Action, serializer: serializers.Serializer
) -> AgentChange:
    """Record *action* with the input of the valid *serializer* as a
    proposal for *user*'s AI app, and do nothing else: a person decides it.

    Only a tier B or C action is ever proposed; a tier A one (a draft, a
    read) applies at once or answers directly. The input is stored as the
    serializer represents it once validated, so the person sees exactly
    what will be applied, and it is validated again when applied.
    """
    if action.tier == Tier.A:
        raise ValueError(f"{action.name} is tier A and is never proposed")
    started = time.monotonic()
    fields = log_fields(user, action)
    validated = serializer.validated_data
    stored = json.loads(json.dumps(serializer.data, cls=JSONEncoder))
    ttl = int(store_settings.store_setting("AGENT_PROPOSAL_TTL_MINUTES"))
    # ``current_state`` locks the rows it reads, which needs the transaction.
    with transaction.atomic():
        change = AgentChange.objects.create(
            action=action.name,
            tier=action.tier,
            state=ChangeState.PROPOSED,
            staff=user,
            agent_client=agent_client(user),
            agent_client_id=agent_client_id(user),
            input_ids=input_ids(action, validated),
            input=stored,
            expected_state=state_digest(action, user, validated),
            expires_at=timezone.now() + timedelta(minutes=ttl),
        )
    logger.info(
        "AI app action %s proposed",
        action.name,
        extra={
            "fields": {
                **fields,
                "outcome": change.state,
                "change": str(change.pk),
                "duration_ms": elapsed_ms(started),
            }
        },
    )
    return change


def apply(change_id: Any, user: Any) -> tuple[AgentChange, Action, Model]:
    """Apply the waiting proposal *change_id* as *user*, the person who
    confirms it; returns the change, its action and the object the action
    changed.

    Refusals: no such action or a tier A one (404), a store feature off
    (the feature's 404), *user* without the action's permission (403),
    already decided or expired (409 ``ProposalNotOpen``; an overdue
    proposal is marked expired and kept so), a state that moved on (409
    ``ProposalStale``), or the input no longer valid (400).
    """
    started = time.monotonic()
    expired = False
    fields: dict[str, Any] = {}
    try:
        with transaction.atomic():
            change = AgentChange.objects.select_for_update().get(pk=change_id)
            fields = {
                "action": change.action,
                "tier": change.tier,
                "staff_id": change.staff_id,
                "agent_client_id": change.agent_client_id,
                "change": str(change.pk),
            }
            _require_open(change)
            if _overdue(change):
                _settle(change, ChangeState.EXPIRED, None)
                expired = True
            else:
                applied = _apply_locked(change, user)
    except Exception as error:
        logger.warning(
            "AI app proposal %s failed",
            change_id,
            extra={
                "fields": {
                    **fields,
                    "outcome": "failed",
                    "code": error_code(error),
                    "duration_ms": elapsed_ms(started),
                }
            },
        )
        raise
    if expired:
        logger.warning(
            "AI app proposal %s failed",
            change_id,
            extra={
                "fields": {
                    **fields,
                    "outcome": "failed",
                    "code": "proposal_expired",
                    "duration_ms": elapsed_ms(started),
                }
            },
        )
        raise ProposalNotOpen(ChangeState.EXPIRED)
    change, action, target = applied
    logger.info(
        "AI app proposal %s applied",
        change.action,
        extra={
            "fields": {
                **fields,
                "outcome": change.state,
                "target": f"{change.target_type}:{change.target_id}",
                "decided_by": change.decided_by_id,
                "duration_ms": elapsed_ms(started),
            }
        },
    )
    return change, action, target


def decline(change_id: Any, user: Any) -> AgentChange:
    """A person declines the waiting proposal; its input is dropped."""
    with transaction.atomic():
        change = AgentChange.objects.select_for_update().get(pk=change_id)
        _require_open(change)
        if _overdue(change):
            _settle(change, ChangeState.EXPIRED, None)
            declined = False
        else:
            _settle(change, ChangeState.DECLINED, user)
            declined = True
    if not declined:
        raise ProposalNotOpen(ChangeState.EXPIRED)
    logger.info(
        "AI app proposal %s declined",
        change.action,
        extra={
            "fields": {
                "action": change.action,
                "change": str(change.pk),
                "outcome": change.state,
                "decided_by": change.decided_by_id,
            }
        },
    )
    return change


def effective_state(change: AgentChange) -> str:
    """The state a reader should see: a waiting proposal past its time is
    expired, whether or not the sweep has marked it yet."""
    if change.state == ChangeState.PROPOSED and _overdue(change):
        return ChangeState.EXPIRED
    return change.state


def expire_due() -> int:
    """Mark every waiting proposal past its time expired, dropping its
    input; returns how many. A proposal being applied is locked by its own
    transaction, so it is decided there, not here."""
    return AgentChange.objects.filter(
        state=ChangeState.PROPOSED, expires_at__lte=timezone.now()
    ).update(state=ChangeState.EXPIRED, input=None, decided_at=timezone.now())


def _overdue(change: AgentChange) -> bool:
    """A waiting proposal always has its expiry (a check constraint)."""
    assert change.expires_at is not None
    return change.expires_at <= timezone.now()


def _require_open(change: AgentChange) -> None:
    if change.state != ChangeState.PROPOSED:
        raise ProposalNotOpen(change.state)


def _settle(
    change: AgentChange, state: ChangeState, decided_by: Any | None
) -> None:
    """End a proposal: its state, who decided it and when, and no input."""
    change.state = state
    change.input = None
    change.decided_at = timezone.now()
    change.decided_by = decided_by
    change.save(
        update_fields=[
            "state",
            "input",
            "decided_at",
            "decided_by_id",
        ]
    )


def _apply_locked(
    change: AgentChange, user: Any
) -> tuple[AgentChange, Action, Model]:
    action = REGISTRY.get(change.action)
    # A proposal is only ever B or C: a tier A action named by a stored row
    # is not one this registry can apply.
    if action is None or action.tier == Tier.A:
        raise NotFound(_("There is no such action."), code=UNKNOWN_ACTION)
    # A store feature switched off since the proposal ends it: the
    # feature's own 404.
    if not features_on(action):
        raise NotFound()
    # The person's own permission, read again inside the transaction.
    if not user.has_perm(action.permission):
        raise PermissionDenied(
            _("Your role in this store does not allow this action.")
        )
    serializer = action.input_serializer(data=change.input)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    if state_digest(action, user, data) != change.expected_state:
        raise ProposalStale
    ids = input_ids(action, data)
    target = action.run(user, data)
    change.input_ids = ids
    change.target_type = target._meta.label
    change.target_id = str(target.pk)
    _settle(change, ChangeState.APPLIED, user)
    change.save(update_fields=["input_ids", "target_type", "target_id"])
    return change, action, target
