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

``propose`` refuses (409 ``too_many_proposals``) once the person's AI app
has ``STAFF_AGENT_WAITING_PROPOSALS_LIMIT`` proposals waiting in the store.

``apply`` and ``decline`` are a person's: an AI app's token is refused
both. ``apply`` runs inside one transaction with the row locked: it
refuses a proposal that was decided or expired, the store's AI access or
a feature the action needs switched off since, a person who does not hold
the action's permission, a proposer who could no longer make the change
through their AI app (no longer active staff on the store's team, their
role no longer opens the action, or the app is no longer connected to the
store for them), an input that no longer validates and a
state that changed since the proposal (a value changed since is refused,
never overwritten), then runs the service. A service error rolls the
whole transaction back and leaves the proposal waiting.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timedelta
from datetime import time as time_of_day
from typing import Any

from django import db
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import F, Model
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from rest_framework import serializers, status
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
)
from rest_framework.utils.encoders import JSONEncoder

from agent.actions.areas import REGISTRY
from agent.actions.registry import UNKNOWN_ACTION, Action, role_allows
from agent.actions.run import elapsed_ms, error_code, input_ids, log_fields
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.staff_auth import (
    SCOPE_NOT_GRANTED,
    connected_scopes,
    store_staff_problem,
)
from core import store_settings
from core.db.locks import held_across_calls
from tenant import features
from tenant.staff_actors import (
    agent_client,
    agent_client_id,
    resolve_staff,
    staff_id,
)

logger = logging.getLogger(__name__)

#: A person has to be sent to the admin, sign in, read the proposal and
#: decide it: below this a proposal could expire before anyone can.
MIN_PROPOSAL_TTL_MINUTES = 10
#: A week: a proposal waits on a state read when it was made, and one
#: left longer is more likely refused as stale than worth deciding.
MAX_PROPOSAL_TTL_MINUTES = 7 * 24 * 60

#: The store feature every AI app's access to a store hangs on.
STAFF_AI_ACCESS = "staff_ai_access"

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


class TooManyProposals(APIException):
    """The AI app already has as many proposals waiting for its person in
    this store as it may (``STAFF_AGENT_WAITING_PROPOSALS_LIMIT``)."""

    status_code = status.HTTP_409_CONFLICT
    default_code = "too_many_proposals"
    default_detail = _(
        "Too many changes this AI app asked for are waiting for a decision. "
        "Decide them in the store admin, or wait for them to expire, then "
        "ask again."
    )


def validate_proposal_ttl_minutes_setting(value: object) -> bool:
    """django-extra-settings validator for ``AGENT_PROPOSAL_TTL_MINUTES``."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and MIN_PROPOSAL_TTL_MINUTES <= value <= MAX_PROPOSAL_TTL_MINUTES
    )


def state_digest(action: Action, data: dict[str, Any]) -> str:
    """The digest of what *action* would change, and publish, now.

    Only a tier B or C action has a ``current_state`` (the registry
    holds it to one). The digest, not the values, is kept: they may be
    text the store would not want repeated in a log of AI changes.
    """
    if action.current_state is None:
        raise ValueError(f"{action.name} has no current_state")
    state: Any = action.current_state(data)
    if action.publishes is not None:
        # One language: labels and names follow the reader's, and the
        # proposer's and the approver's may differ.
        with translation.override(settings.LANGUAGE_CODE):
            published = [
                (str(label), str(value))
                for label, value in action.publishes(data)
            ]
        state = {"overwrites": state, "publishes": published}
    canonical = json.dumps(
        state, cls=_DigestEncoder, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class _DigestEncoder(DjangoJSONEncoder):
    """Django's encoder, with times kept to the microsecond: it cuts them
    to the millisecond, so a change within one would leave the digest
    as it was."""

    def default(self, o: Any) -> Any:
        if isinstance(o, datetime | time_of_day):
            return o.isoformat()
        return super().default(o)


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
    what will be applied; that stored input is validated again here, and
    the digest and ids are taken from the result, exactly as ``apply``
    will take them. It must validate back to itself: an input that a
    validator changes again each time would apply another value than the
    person approves, which is a defect of the action
    (``ImproperlyConfigured``, a 500 naming it), and nothing is stored.

    Refused with 409 ``too_many_proposals`` while the AI app already has
    ``STAFF_AGENT_WAITING_PROPOSALS_LIMIT`` proposals waiting for *user*
    in this store; the count is taken under a lock of its own, so two
    calls at once cannot both take the last place.
    """
    if action.tier == Tier.A:
        raise ValueError(f"{action.name} is tier A and is never proposed")
    started = time.monotonic()
    fields = log_fields(user, action)
    try:
        change = _record(user, action, serializer)
    except Exception as error:
        logger.warning(
            "AI app action %s not proposed",
            action.name,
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


def _record(
    user: Any, action: Action, serializer: serializers.Serializer
) -> AgentChange:
    """Store the proposal: ``propose`` without its log line."""
    stored = _represented(serializer)
    # The digest and the ids come from the stored input, validated as the
    # apply will validate it, so the two read the same data.
    validated = _fixed_point(action, stored)
    ttl = int(store_settings.store_setting("AGENT_PROPOSAL_TTL_MINUTES"))
    # ``current_state`` locks the rows it reads, which needs the transaction.
    with transaction.atomic():
        _require_room(user)
        return AgentChange.objects.create(
            action=action.name,
            tier=action.tier,
            state=ChangeState.PROPOSED,
            staff=user,
            agent_client=agent_client(user),
            agent_client_id=agent_client_id(user),
            input_ids=input_ids(action, validated),
            input=stored,
            expected_state=state_digest(action, validated),
            expires_at=timezone.now() + timedelta(minutes=ttl),
        )


def apply(change_id: Any, user: Any) -> tuple[AgentChange, Action, Model]:
    """Apply the waiting proposal *change_id* as *user*, the person who
    confirms it; returns the change, its action and the object the action
    changed.

    Refusals: *user* is an AI app (403 ``person_required``), no such
    action or a tier A one (404), the store's AI access or a feature the
    action needs off (the feature's 404), *user* without the action's
    permission (403), the proposer no longer able to make it through their
    AI app (403 ``proposer_not_allowed``) or the app disconnected from this
    store (403 ``app_not_connected``), already decided or expired (409
    ``ProposalNotOpen``; an overdue proposal is marked expired and kept
    so), a state that moved on (409 ``ProposalStale``), or the input no
    longer valid (400).
    """
    started = time.monotonic()
    # None while nothing was applied: then the proposal ran out of time.
    applied: tuple[AgentChange, Action, Model] | None = None
    fields: dict[str, Any] = {}
    try:
        _require_person(user)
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
    if applied is None:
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
    """A person declines the waiting proposal; its input is dropped.

    Refused to an AI app (403 ``person_required``) and to a person who may
    not decline it (``may_decline``, 403)."""
    _require_person(user)
    with transaction.atomic():
        change = AgentChange.objects.select_for_update().get(pk=change_id)
        if not may_decline(user, change):
            raise PermissionDenied(
                _("Your role in this store does not allow this action.")
            )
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


def may_decline(user: Any, change: AgentChange) -> bool:
    """Whether *user* may decline *change*: who may make that change
    themselves (the action's own permission), or anyone who can reach it
    once its action is gone, since nobody could approve it."""
    action = REGISTRY.get(change.action)
    return action is None or user.has_perm(action.permission)


def expire_due() -> int:
    """Mark every waiting proposal past its time expired, dropping its
    input and recording that it ended at its ``expires_at``; returns how
    many. A proposal being applied is locked by its own transaction, so it
    is decided there, not here."""
    return AgentChange.objects.filter(
        state=ChangeState.PROPOSED, expires_at__lte=timezone.now()
    ).update(state=ChangeState.EXPIRED, input=None, decided_at=F("expires_at"))


def _overdue(change: AgentChange) -> bool:
    """A waiting proposal always has its expiry (a check constraint)."""
    assert change.expires_at is not None
    return change.expires_at <= timezone.now()


def _require_person(user: Any) -> None:
    """A proposal is decided by a person in their own signed-in admin,
    never through an AI app's token."""
    if agent_client(user) is not None:
        raise PermissionDenied(
            _("A person decides this in the store admin, not an AI app."),
            code="person_required",
        )


def _require_room(user: Any) -> None:
    """Refuse a proposal past ``STAFF_AGENT_WAITING_PROPOSALS_LIMIT`` for
    *user* and their AI app. Runs inside the transaction that records it,
    under a lock taken for that person, app and store, so the count and
    the insert are one step."""
    staff, client = staff_id(user), agent_client_id(user)
    with held_across_calls(
        f"agent-proposals:{db.connection.schema_name}:{staff}:{client}"
    ):
        waiting = AgentChange.objects.filter(
            state=ChangeState.PROPOSED,
            expires_at__gt=timezone.now(),
            staff_id=staff,
            agent_client_id=client,
        ).count()
    if waiting >= settings.STAFF_AGENT_WAITING_PROPOSALS_LIMIT:
        raise TooManyProposals


def _represented(serializer: serializers.Serializer) -> Any:
    """What a valid *serializer* represents, as the JSON a proposal
    stores."""
    return json.loads(json.dumps(serializer.data, cls=JSONEncoder))


def _fixed_point(action: Action, stored: Any) -> dict[str, Any]:
    """*stored*, which the action's input serializer just represented,
    validated again; refused as a defect of the action unless it
    validates and represents back to exactly *stored*: what the person
    reads is then what ``apply`` validates and writes. A second pass that
    refuses what the first produced is the action's fault too, never the
    request's."""
    serializer = action.input_serializer(data=stored)
    if not serializer.is_valid() or _represented(serializer) != stored:
        raise ImproperlyConfigured(
            f"Action {action.name!r}: its input does not validate back to "
            "itself, so a proposal would apply another value than the "
            "person approves. Make its validators keep a value they "
            "already returned."
        )
    return serializer.validated_data


def _still_reads(action: Action, stored: Any) -> dict[str, Any]:
    """The stored input of a waiting proposal, validated by the action as
    it is now: its 400 when it no longer validates, and ``ProposalStale``
    when it would apply another value than the one the person reads (the
    action changed since, by a deploy)."""
    serializer = action.input_serializer(data=stored)
    serializer.is_valid(raise_exception=True)
    if _represented(serializer) != stored:
        raise ProposalStale
    return serializer.validated_data


def _require_proposer(change: AgentChange, action: Action) -> None:
    """Refuse unless the person whose AI app proposed *change* could
    still make it through that app, as the app's token is held to on
    every call: active staff on this store's team whose role opens the
    action (``staff_auth.store_staff_problem``, ``registry.role_allows``),
    the app still connected to this store for them and still holding the
    action's scope (``staff_auth.connected_scopes``)."""
    proposer = resolve_staff([change.staff_id]).get(change.staff_id)
    if not (
        proposer is not None
        and store_staff_problem(proposer) is None
        and role_allows(proposer, action)
    ):
        raise PermissionDenied(
            _(
                "The team member whose AI app asked for this can no longer "
                "make this change through it."
            ),
            code="proposer_not_allowed",
        )
    scopes = connected_scopes(proposer, change.agent_client_id)
    if scopes is None:
        raise PermissionDenied(
            _(
                "The AI app that asked for this is no longer connected to "
                "this store."
            ),
            code="app_not_connected",
        )
    if action.scope not in scopes:
        raise PermissionDenied(
            _(
                "The AI app that asked for this is no longer allowed it: it "
                "was connected again without it."
            ),
            code=SCOPE_NOT_GRANTED,
        )


def _require_open(change: AgentChange) -> None:
    if change.state != ChangeState.PROPOSED:
        raise ProposalNotOpen(change.state)


def _settle(
    change: AgentChange,
    state: ChangeState,
    decided_by: Any | None,
    *also: str,
) -> None:
    """End a proposal in one write: its state, who decided it and when (an
    expired one ended at its ``expires_at``), no input, and the fields
    named in *also*, set by the caller."""
    change.state = state
    change.input = None
    change.decided_at = (
        change.expires_at if state == ChangeState.EXPIRED else timezone.now()
    )
    change.decided_by = decided_by
    change.save(
        update_fields=[
            "state",
            "input",
            "decided_at",
            "decided_by_id",
            *also,
        ]
    )


def _apply_locked(
    change: AgentChange, user: Any
) -> tuple[AgentChange, Action, Model] | None:
    """Run the waiting *change* as *user*, or None when it ran out of time
    while the rows it would overwrite were being locked: then it is
    marked expired in this transaction and nothing is run."""
    action = REGISTRY.get(change.action)
    # A proposal is only ever B or C: a tier A action named by a stored row
    # is not one this registry can apply.
    if action is None or action.tier == Tier.A:
        raise NotFound(_("There is no such action."), code=UNKNOWN_ACTION)
    # The store's AI access, or a feature the action needs, switched off
    # since the proposal ends it: a 404, as the feature's routes answer.
    if not features.feature_on(STAFF_AI_ACCESS):
        raise NotFound(_("AI changes are switched off for this store."))
    if not features_on(action):
        raise NotFound(
            _("The feature this change needs is switched off for this store.")
        )
    # The approver's permission, checked here whatever the page offered.
    # Their role is what this request loaded (Django and the membership
    # lookup cache it on the user object), not read again.
    if not user.has_perm(action.permission):
        raise PermissionDenied(
            _("Your role in this store does not allow this action.")
        )
    _require_proposer(change, action)
    data = _still_reads(action, change.input)
    digest = state_digest(action, data)
    # ``current_state`` may have waited for its row locks; the time spent
    # there counts, and an expiry is settled before a stale state is
    # refused, which would leave the input stored.
    if _overdue(change):
        _settle(change, ChangeState.EXPIRED, None)
        return None
    if digest != change.expected_state:
        raise ProposalStale
    ids = input_ids(action, data)
    target = action.run(user, data)
    change.input_ids = ids
    change.target_type = target._meta.label
    change.target_id = str(target.pk)
    _settle(
        change,
        ChangeState.APPLIED,
        user,
        "input_ids",
        "target_type",
        "target_id",
    )
    return change, action, target
