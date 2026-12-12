"""The writes a store's AI app may make: one declaration per action.

An action is everything the agent gateway needs to offer it as an MCP
tool and everything Django needs to run it: its name, its text in the
store's languages, the scope granted on the consent page, the Django
permission the person's role must hold, its tier, its input and output
serializers and the service call. A new write is a new ``Action`` in an
area module (``agent/actions/<area>.py``) added to ``REGISTRY``'s tuple
(``agent.actions.areas``);
the gateway reads the catalogue (``GET /api/v1/agent/staff/actions``) and
needs no release. Read ``docs/agent-actions.md``.

``Registry`` refuses a declaration that could open more than it says: a
scope that is not a write scope (``agent.staff.STAFF_WRITE_SCOPES``), a
permission not in ``app_label.codename`` form or outside the apps its
scope covers, a tier above its scope's ceiling, an unknown store feature,
an audit field that could hold free text, a duplicate name, and, until
proposals exist (django#987), any tier but A.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import get_language
from django_stubs_ext import StrOrPromise
from rest_framework import serializers
from rest_framework.relations import ManyRelatedField, PrimaryKeyRelatedField

from agent.actions.schema import input_schema
from agent.enum import Tier
from agent.staff import STAFF_SCOPE_PERMISSIONS, STAFF_WRITE_SCOPES
from tenant.features import STORE_FEATURES

#: An action's name is its MCP tool name.
ACTION_NAME = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
PERMISSION = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")

#: The fields whose values are ids, the only input an ``AgentChange``
#: records: no field that can carry text a person typed. A
#: ``ManyRelatedField`` (``many=True``) holds ids when its child does
#: (``holds_ids``).
ID_FIELDS: tuple[type[serializers.Field], ...] = (
    PrimaryKeyRelatedField,
    serializers.IntegerField,
    serializers.UUIDField,
)

#: How many hex characters of the catalogue's sha256 make its version.
VERSION_LENGTH = 16

#: A write returns the object it changed, a read the data it found.
type Run = Callable[[Any, dict[str, Any]], Any]


@dataclass(frozen=True, kw_only=True)
class Action:
    """One write an AI app may make for a staff member.

    ``run`` takes the user and the validated input and returns the object
    it changed; it never takes the request, so a change applied later
    (django#987) runs the same call. The input serializer gets no request
    in its context for the same reason.

    ``read_only`` marks a read: it finds data and changes nothing, so it
    needs a read scope and a ``view_*`` permission, is always tier A, is
    never proposed (it does not go through ``agent.actions.run``, which
    writes the ``AgentChange``) and is run at ``.../actions/<name>/read``.
    Its ``run`` returns plain data for its ``output_serializer``.

    ``features`` names the store features (``tenant.features``) the
    action needs: while one is off the action is missing from the
    catalogue and a call answers the feature's own 404.

    ``destructive_hint`` and ``idempotent_hint`` are the MCP tool
    annotations of the same names (``ToolAnnotations``), which the gateway
    passes on: destructive when the action may change or remove what
    exists rather than only add, idempotent when calling it again with the
    same arguments has no further effect on the store. Only the action
    knows either, so each declaration states both; neither has a default.
    """

    name: str
    title: StrOrPromise
    description: StrOrPromise
    scope: str
    permission: str
    tier: Tier
    input_serializer: type[serializers.Serializer]
    output_serializer: type[serializers.Serializer]
    run: Run
    destructive_hint: bool
    idempotent_hint: bool
    audit_fields: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
    read_only: bool = False


@dataclass(frozen=True)
class Catalogue:
    """Every action in one language, and the version of that list."""

    entries: tuple[Mapping[str, Any], ...]
    version: str


def _shared_problems(action: Action) -> Iterable[str]:
    """What a read and a write must both satisfy."""
    if not ACTION_NAME.match(action.name):
        yield f"name must match {ACTION_NAME.pattern}"
    for feature in action.features:
        if feature not in STORE_FEATURES:
            yield f"feature {feature!r} is not a store feature"


def _read_problems(action: Action) -> Iterable[str]:
    """A read opens no more than the view of one area: its read scope, a
    ``view_*`` permission of that scope's own app, and nothing a write
    could do (tier A, so it is never proposed; no record of ids)."""
    scope_permission = STAFF_SCOPE_PERMISSIONS.get(action.scope)
    if scope_permission is None:
        yield f"scope {action.scope!r} is not a staff scope"
    elif action.scope in STAFF_WRITE_SCOPES:
        yield f"scope {action.scope!r} is a write scope"
    elif not action.scope.endswith(":read"):
        yield f"scope {action.scope!r} is not a read scope"
    if not PERMISSION.match(action.permission):
        yield (
            f"permission {action.permission!r} is not in "
            "app_label.codename form"
        )
    else:
        app_label, _, codename = action.permission.partition(".")
        if not codename.startswith("view_"):
            yield f"permission {action.permission!r} is not a view permission"
        if scope_permission is not None and (
            app_label != scope_permission.partition(".")[0]
        ):
            yield (
                f"permission {action.permission!r} is outside the app "
                f"{action.scope!r} covers"
            )
    if action.tier != Tier.A:
        yield "a read is tier A"
    if action.destructive_hint or not action.idempotent_hint:
        yield "a read is not destructive and is idempotent"
    if action.audit_fields:
        yield "a read records nothing, so it has no audit fields"


def _problems(action: Action) -> Iterable[str]:
    yield from _shared_problems(action)
    if action.read_only:
        yield from _read_problems(action)
        return
    write_scope = STAFF_WRITE_SCOPES.get(action.scope)
    if action.scope not in STAFF_SCOPE_PERMISSIONS:
        yield f"scope {action.scope!r} is not a staff scope"
    elif write_scope is None:
        yield f"scope {action.scope!r} is not a write scope"
    if not PERMISSION.match(action.permission):
        yield (
            f"permission {action.permission!r} is not in "
            "app_label.codename form"
        )
    elif write_scope is not None and (
        action.permission.partition(".")[0] not in write_scope.app_labels
    ):
        yield (
            f"permission {action.permission!r} is outside the apps "
            f"{action.scope!r} covers ({', '.join(sorted(write_scope.app_labels))})"
        )
    if write_scope is not None and action.tier.rank > write_scope.max_tier.rank:
        yield (
            f"tier {action.tier.upper()} is above the ceiling of "
            f"{action.scope!r} ({write_scope.max_tier.upper()})"
        )
    if action.tier != Tier.A:
        yield f"tier {action.tier.upper()} needs proposals (django#987)"
    fields = action.input_serializer().fields
    for name in action.audit_fields:
        audit_field = fields.get(name)
        if audit_field is None:
            yield f"audit field {name!r} is not an input field"
        elif not holds_ids(audit_field):
            yield f"audit field {name!r} does not hold ids"
        elif audit_field.source != name:
            # The record reads the validated input by the field's name.
            yield f"audit field {name!r} reads another source"


def holds_ids(field: serializers.Field) -> bool:
    """Whether every value *field* validates to is an id."""
    if isinstance(field, ManyRelatedField):
        return holds_ids(field.child_relation)
    return isinstance(field, ID_FIELDS)


class Registry:
    """The actions on offer, checked once when the registry is built."""

    def __init__(self, actions: Iterable[Action]) -> None:
        self._actions: dict[str, Action] = {}
        for action in actions:
            problems = list(_problems(action))
            if action.name in self._actions:
                problems.append("the name is taken")
            if problems:
                raise ImproperlyConfigured(
                    f"Action {action.name!r}: {'; '.join(problems)}."
                )
            self._actions[action.name] = action
        # Keyed by the active language; None while translation is off.
        self._catalogues: dict[str | None, Catalogue] = {}

    def __iter__(self):
        return iter(self._actions.values())

    def get(self, name: str) -> Action | None:
        return self._actions.get(name)

    def catalogue(self) -> Catalogue:
        """Every action in the active language, built once per language.

        The version hashes the whole list, not what one caller may use,
        so it changes exactly when a deploy changes an action.
        """
        language = get_language()
        catalogue = self._catalogues.get(language)
        if catalogue is None:
            entries = tuple(_entry(action) for action in self)
            canonical = json.dumps(
                entries, sort_keys=True, separators=(",", ":")
            )
            catalogue = Catalogue(
                entries=entries,
                version=hashlib.sha256(canonical.encode()).hexdigest()[
                    :VERSION_LENGTH
                ],
            )
            self._catalogues[language] = catalogue
        return catalogue


def _entry(action: Action) -> dict[str, Any]:
    return {
        "name": action.name,
        "title": str(action.title),
        "description": str(action.description),
        "tier": action.tier.value,
        "scope": action.scope,
        "destructive_hint": action.destructive_hint,
        "idempotent_hint": action.idempotent_hint,
        "read_only_hint": action.read_only,
        "input_schema": input_schema(action.input_serializer),
    }
