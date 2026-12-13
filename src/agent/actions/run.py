"""Running an action: its service call and its record, in one transaction.

The view has checked the scope, the permissions and the input; this runs
what is left. A tier A action applies at once. A tier B or C one is
proposed instead and applied on confirmation (``agent.actions.proposals``,
which logs with the helpers here).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from typing import Any

from django.db import transaction
from django.db.models import Model
from rest_framework.exceptions import APIException

from agent.actions.registry import Action
from agent.enum import ChangeState
from agent.models import AgentChange
from tenant.staff_actors import agent_client, agent_client_id, staff_id

logger = logging.getLogger(__name__)


def run_action(
    user: Any, action: Action, validated_data: dict[str, Any]
) -> tuple[AgentChange, Model]:
    """Apply *action* for *user* and record it; returns the record and
    the object the action changed.

    Either both commit or neither: a service error rolls the change and
    its record back and reaches the caller unchanged (its own code, such
    as 409 ``revision_conflict``). One log line per run, with ids only.
    """
    started = time.monotonic()
    fields = log_fields(user, action)
    # Read before the service runs: it may consume its input.
    ids = input_ids(action, validated_data)
    try:
        with transaction.atomic():
            target = action.run(user, validated_data)
            change = AgentChange.objects.create(
                action=action.name,
                tier=action.tier,
                state=ChangeState.APPLIED,
                staff=user,
                agent_client=agent_client(user),
                agent_client_id=agent_client_id(user),
                target_type=target._meta.label,
                target_id=str(target.pk),
                input_ids=ids,
            )
    except Exception as error:
        logger.warning(
            "AI app action %s failed",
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
        "AI app action %s applied",
        action.name,
        extra={
            "fields": {
                **fields,
                "outcome": change.state,
                "change": str(change.pk),
                "target": f"{change.target_type}:{change.target_id}",
                "duration_ms": elapsed_ms(started),
            }
        },
    )
    return change, target


def log_fields(user: Any, action: Action) -> dict[str, Any]:
    """What every log line about a run names: ids and the action, never
    the input."""
    return {
        "action": action.name,
        "tier": action.tier.value,
        "staff_id": staff_id(user),
        "agent_client_id": agent_client_id(user),
    }


def error_code(error: Exception) -> str:
    """The error's API code (``docs/error-contract.md``), or its class
    name for anything that is not an API error."""
    if isinstance(error, APIException):
        codes = error.get_codes()
        return codes if isinstance(codes, str) else error.default_code
    return type(error).__name__


def elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def input_ids(action: Action, validated_data: dict[str, Any]) -> dict[str, Any]:
    """The ids the input named, by field, as JSON: the registry admits
    only fields that hold ids (``registry.holds_ids``)."""
    return {
        name: _id(validated_data[name])
        for name in action.audit_fields
        if name in validated_data
    }


def _id(value: Any) -> Any:
    """An id as JSON: an integer stays one, anything else (a UUID) is
    its text."""
    if isinstance(value, Model):
        return _id(value.pk)
    if isinstance(value, Iterable) and not isinstance(value, str):
        return [_id(item) for item in value]
    if isinstance(value, int):
        return value
    return str(value)
