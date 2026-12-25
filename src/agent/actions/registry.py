"""The reads and writes a store's AI app may make: one declaration per
action.

An action is everything the agent gateway needs to offer it as an MCP
tool and everything Django needs to run it: its name, its text in the
store's languages, the scope granted on the consent page, the Django
permission the person's role must hold, its tier, its input and output
serializers and the service call. A new action is a new ``Action`` in an
area module (``agent/actions/<area>.py``) added to ``REGISTRY``'s tuple
(``agent.actions.areas``);
the gateway reads the catalogue (``GET /api/v1/agent/staff/actions``) and
needs no release. Read ``docs/agent-actions.md``.

``Registry`` refuses a declaration that could open more than it says: a
write whose scope is not a write scope (``agent.staff.STAFF_WRITE_SCOPES``), a
permission not in ``app_label.codename`` form or outside the apps its
scope covers, a tier above its scope's ceiling, an unknown store feature,
an audit field that could hold free text, a duplicate name, a tier B or
C action that cannot say what it would change (``current_state``) and a
tier A action that names one. A read (``Action.read_only``) is held to
its own rules (``_read_problems``): a read scope, a ``view_*`` permission
of that scope's app, tier A, not destructive, idempotent, and no audit
fields or ``current_state``.

A tier B or C action's input is stored while a person decides it, and
applied later, so its input serializer is held to more, at any depth: no
read-only field (it takes no input, yet what it represents would be
stored, unchecked), no write-only field and no optional nullable field without a default (a
proposal keeps what the serializer represents, which leaves the first out
and reads the second back as null when it was left out), no text or list
without a ``max_length``, no list whose items no field checks, no mapping
and no ``many=True`` relation (what a proposal stores is bounded: a list of
primary keys with a ``max_length`` instead), and no relation found by anything but its primary key (the
stored id names the same object when it is applied), and no field of a type
these checks do not know (``CHECKED_FIELDS``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db.models.fields.files import FieldFile
from django.utils.translation import get_language
from django_stubs_ext import StrOrPromise
from rest_framework import serializers
from rest_framework.fields import _UnvalidatedField, empty
from rest_framework.relations import (
    ManyRelatedField,
    PrimaryKeyRelatedField,
    RelatedField,
)

from agent.actions.schema import input_schema
from agent.enum import Tier
from agent.staff import (
    STAFF_SCOPE_PERMISSIONS,
    STAFF_WRITE_SCOPES,
    role_has_permission,
    role_permission_holds,
)
from tenant.features import STORE_FEATURES

#: The code of the 404 for an action that does not exist.
UNKNOWN_ACTION = "unknown_action"

#: An action's name is its MCP tool name.
ACTION_NAME = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
PERMISSION = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")

#: The fields whose values are ids, the only input an ``AgentChange``
#: records: no field that can carry text a person typed. A
#: ``ManyRelatedField`` (``many=True``) or a ``ListField`` holds ids when
#: its child does (``holds_ids``).
ID_FIELDS: tuple[type[serializers.Field], ...] = (
    PrimaryKeyRelatedField,
    serializers.IntegerField,
    serializers.UUIDField,
)


#: Input fields that take a mapping of any size, which nothing bounds.
UNBOUNDED_FIELDS: tuple[type[serializers.Field], ...] = (
    serializers.DictField,
    serializers.JSONField,
)

#: The fields a proposal's checks know how to hold. A tier B or C input of
#: any other type is refused: nothing would check what it stores.
CHECKED_FIELDS: tuple[type[serializers.Field], ...] = (
    serializers.BooleanField,
    serializers.CharField,
    serializers.ChoiceField,
    serializers.DateField,
    serializers.DateTimeField,
    serializers.DecimalField,
    serializers.DurationField,
    serializers.FloatField,
    serializers.IntegerField,
    serializers.ListField,
    serializers.ListSerializer,
    serializers.Serializer,
    serializers.TimeField,
    serializers.UUIDField,
    PrimaryKeyRelatedField,
)

#: The field types with a refusal of their own below, so they are not
#: also reported as unknown.
REFUSED_FIELDS: tuple[type[serializers.Field], ...] = (
    *UNBOUNDED_FIELDS,
    ManyRelatedField,
    RelatedField,
    _UnvalidatedField,
)

#: How many hex characters of the catalogue's sha256 make its version.
VERSION_LENGTH = 16

#: A write returns the object it changed, a read the data it found.
type Run = Callable[[Any, dict[str, Any]], Any]

#: What an action would change, as JSON: the values its ``run`` is about
#: to overwrite, read now from the validated input alone.
type CurrentState = Callable[[dict[str, Any]], Mapping[str, Any]]

#: What follows from a proposed change beyond the values it writes, in
#: the reader's language, one sentence each.
type Effects = Callable[[dict[str, Any]], Iterable[StrOrPromise]]

#: What a change puts before shoppers that they do not see yet: a label
#: and the value, as it is stored now.
type Publishes = Callable[
    [dict[str, Any]], Iterable[tuple[StrOrPromise, StrOrPromise | FieldFile]]
]


@dataclass(frozen=True, kw_only=True)
class Action:
    """One write an AI app may make for a staff member.

    ``run`` takes the user and the validated input and returns the object
    it changed; it never takes the request, so a change applied later (a
    tier B or C proposal, ``agent.actions.proposals``) runs the same call.
    The input serializer gets no request in its context for the same
    reason.

    ``effects`` is what a tier B or C action may declare for the person
    deciding it: what else follows (products hidden with a category,
    customers told of a lower price) or what they must read to decide (a
    review's text). Sentences, from the validated input alone, read when
    the proposal's page is opened; they are no part of the digest.

    ``publishes`` is what an action that shows shoppers something hidden
    until now must declare: every value of it an AI app may have written
    without approval while it was hidden. The proposal's page shows them
    all, links and images spelled out, and they are part of the digest:
    one that changes after the proposal is not published unread. It reads
    and locks as ``current_state`` does, in the reader's language on the
    page and in the platform's for the digest.

    ``current_state`` is what a tier B or C action declares so a proposal
    is never applied over a change made since: it takes the validated
    input and returns, as JSON, the values ``run`` would overwrite (a
    price, a status), nothing when it only adds. It takes no user: it is
    read for the AI app's person when the proposal is made, for whoever
    opens it in the admin and for whoever approves it, and must answer
    the same for each. It is read when the
    proposal is made and again, inside the transaction that applies it,
    and the proposal is refused when the two differ. It must lock the rows
    it reads (``select_for_update``) so nothing changes them between the
    check and ``run``. A tier A action applies at once and names none.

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
    current_state: CurrentState | None = None
    effects: Effects | None = None
    publishes: Publishes | None = None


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
    if action.current_state is not None:
        yield "a read changes nothing, so it has no current_state"
    if action.effects is not None:
        yield "a read changes nothing, so it has no effects"
    if action.publishes is not None:
        yield "a read changes nothing, so it publishes nothing"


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
    if action.tier == Tier.A and action.current_state is not None:
        yield "tier A applies at once and has no state to compare"
    if action.tier == Tier.A and action.effects is not None:
        yield "tier A applies at once, so nobody reads its effects"
    if action.tier == Tier.A and action.publishes is not None:
        yield "tier A applies at once, so it may publish nothing"
    if action.tier != Tier.A and action.current_state is None:
        yield (
            f"tier {action.tier.upper()} is proposed, so it must declare "
            "current_state"
        )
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
    if action.tier != Tier.A:
        yield from _proposed_input_problems(fields)


def _proposed_input_problems(fields: Mapping[str, Any]) -> Iterator[str]:
    """What keeps a tier B or C action's input from being stored as a
    proposal and applied later, at any depth."""
    for path, field in _input_fields(fields):
        if field.read_only:
            # It takes no input, yet what it represents would be stored
            # with the proposal, where none of these checks reach it.
            yield f"input field {path!r} is read-only"
            continue
        if field.write_only:
            # A proposal keeps what the serializer represents of the
            # validated input, and a write-only field is not represented.
            yield f"input field {path!r} is write-only"
        if field.allow_null and not field.required and field.default is empty:
            # Represented as null when it was left out, so the stored
            # input would set what the AI app did not ask to change.
            yield f"input field {path!r} reads back as null when left out"
        if isinstance(field, _UnvalidatedField):
            # A ListField's default child takes any value as an item.
            yield f"input field {path!r} is checked by no field"
        if isinstance(field, ManyRelatedField):
            yield (
                f"input field {path!r} is a many=True relation, which takes "
                "any number of ids: declare a ListField of its relation with "
                "a max_length"
            )
        # Text, and a list of values or of nested inputs: any size unless
        # given a ``max_length``.
        if (
            isinstance(
                field,
                serializers.CharField
                | serializers.ListField
                | serializers.ListSerializer,
            )
            and field.max_length is None
        ):
            yield f"input field {path!r} has no max_length"
        if isinstance(field, UNBOUNDED_FIELDS):
            yield f"input field {path!r} takes a mapping of any size"
        if not isinstance(field, CHECKED_FIELDS + REFUSED_FIELDS):
            yield (
                f"input field {path!r} is a {type(field).__name__}, which "
                "nothing here can check"
            )
        if isinstance(field, RelatedField) and not isinstance(
            field, PrimaryKeyRelatedField
        ):
            yield (
                f"input field {path!r} finds its object by something other "
                "than its primary key"
            )


def _input_fields(
    fields: Mapping[str, Any], prefix: str = ""
) -> Iterator[tuple[str, serializers.Field]]:
    """Every field of an input serializer, by its path
    (``window.starts_at``, ``lines[]``), nested serializers and the items
    of lists included; a read-only field's own fields are not walked."""
    for name, field in fields.items():
        yield from _input_field(f"{prefix}{name}", field)


def _input_field(
    path: str, field: serializers.Field
) -> Iterator[tuple[str, serializers.Field]]:
    yield path, field
    if field.read_only:
        return
    if isinstance(field, serializers.ListField):
        yield from _input_field(f"{path}[]", field.child)
    elif isinstance(field, serializers.ListSerializer):
        # Always built with its child; ``None`` is only the class default.
        if field.child is not None:
            yield from _input_field(f"{path}[]", field.child)
    elif isinstance(field, serializers.Serializer):
        yield from _input_fields(field.fields, f"{path}.")


def role_allows(user: Any, action: Action) -> bool:
    """Whether *user*'s role in the store on the connection opens
    *action* now: the permission of its scope and its own."""
    return role_permission_holds(user, action.scope) and role_has_permission(
        user, action.permission
    )


def holds_ids(field: serializers.Field) -> bool:
    """Whether every value *field* validates to is an id: an id field, or
    a ``many=True`` relation or a ``ListField`` of one."""
    if isinstance(field, ManyRelatedField):
        return holds_ids(field.child_relation)
    if isinstance(field, serializers.ListField):
        return holds_ids(field.child)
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
