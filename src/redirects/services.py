"""Every write of a store's redirects that the admin makes.

The active redirects form no loop, and no chain but one: a redirect may lead
to a temporary redirect, which is one extra step, because pointing it past a
temporary move would keep it there after the move ends. Otherwise a target
that is itself redirected is refused, and a permanent redirect from an
address that others lead to moves those to its target in the same save.

A write of any number of rows changes the store's cache generation, marks the
cache surface and tells ``redirects_changed`` once.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from django import db
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext
from django_tenants.utils import get_public_schema_name

from core.cache import invalidation
from core.utils.tenant_urls import STOREFRONT_LOCALES, storefront_locale_prefix
from redirects.addresses import read_source, read_target, store_hosts
from redirects.models import TO_PATH_MAX_LENGTH, Redirect
from redirects.paths import (
    answering,
    encode_target,
    landings,
    lookup,
    normalise,
    with_query,
)
from redirects.signals import redirects_changed
from tenant import cache as tenant_cache
from tenant.membership import bound_tenant

#: What an edit of a row can change.
_EDITABLE_FIELDS = (
    "from_path",
    "to_path",
    "permanent",
    "is_active",
    "updated_at",
)


@dataclass(frozen=True)
class Plan:
    """What adding redirects to the active ones would do, by source."""

    #: Why a new redirect is refused.
    errors: dict[str, str] = field(default_factory=dict)
    #: Existing redirects that move to a new target.
    moved: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Problem:
    reason: str
    #: The redirects the walk went through.
    through: tuple[str, ...]


class _Graph:
    """The redirects as a visitor meets them. What is known of an address is
    remembered, so a long list is checked in one pass."""

    def __init__(
        self,
        redirects: Mapping[str, str],
        *,
        temporary: Collection[str],
        served: Collection[str],
    ) -> None:
        self.redirects = redirects
        self.temporary = temporary
        self.served = served
        self._loops: dict[str, bool] = {}
        self._finals: dict[str, str] = {}

    def step(self, address: str) -> tuple[str, str] | None:
        """(the redirect that answers *address*, where it leads)."""
        source = answering(self.redirects, address)
        target = lookup(self.redirects, address, served=self.served)
        if source is None or target is None:
            return None
        return source, normalise(target) or "/"

    def loops(self, address: str) -> bool:
        walked: dict[str, None] = {}
        loops = False
        while (known := self._loops.get(address)) is None:
            if address in walked:
                loops = True
                break
            if (step := self.step(address)) is None:
                break
            walked[address] = None
            address = step[1]
        else:
            loops = known
        self._loops.update(dict.fromkeys(walked, loops))
        return loops

    def _final(self, address: str) -> str:
        """Where the permanent redirects from *address* end, short of a
        temporary one. Only for an address that does not loop."""
        walked: list[str] = []
        while (final := self._finals.get(address)) is None:
            step = self.step(address)
            if step is None or step[0] in self.temporary:
                final = address
                break
            walked.append(address)
            address = step[1]
        self._finals.update(dict.fromkeys(walked, final))
        return final

    def problem(self, source: str, landing: str) -> _Problem | None:
        """Why the redirect of *source* cannot send a visitor to
        *landing*."""
        first = self.step(landing)
        if first is None:
            return None
        answered_by, address = first
        if self.loops(landing):
            return _Problem(
                gettext("%(source)s would send visitors round in a loop.")
                % {"source": source},
                (answered_by,),
            )
        if answered_by not in self.temporary:
            return _Problem(
                gettext(
                    "%(address)s is itself redirected, to %(final)s. Lead "
                    "there instead."
                )
                % {"address": landing, "final": unquote(self._final(landing))},
                (answered_by,),
            )
        second = self.step(address)
        if second is None:
            return None
        return _Problem(
            gettext(
                "%(address)s is redirected through more than one step. Lead "
                "to %(next)s instead."
            )
            % {"address": landing, "next": unquote(address)},
            (answered_by, second[0]),
        )


def _problems(
    graph: _Graph, sources: Iterable[str], changed: Mapping[str, str]
) -> dict[str, str]:
    """What is wrong with the redirects of *sources* because of what changed,
    by the new source it is told of. *changed* names, for each redirect that
    is new or moves, the new one that changes it."""
    errors: dict[str, str] = {}
    for source in sources:
        for landing in landings(graph.redirects, source, served=graph.served):
            problem = graph.problem(source, landing)
            if problem is None:
                continue
            for part in (source, *problem.through):
                if (new_source := changed.get(part)) is None:
                    continue
                errors.setdefault(
                    new_source,
                    problem.reason
                    if source == new_source
                    else gettext(
                        "%(source)s already leads here and cannot follow: "
                        "%(reason)s"
                    )
                    % {"source": source, "reason": problem.reason},
                )
                break
    return errors


def _looping(graph: _Graph) -> list[str]:
    """The sources of *graph* that send a visitor round in a loop."""
    return [
        source
        for source in graph.redirects
        if any(
            graph.loops(landing)
            for landing in landings(
                graph.redirects, source, served=graph.served
            )
        )
    ]


def plan(
    existing: Mapping[str, str],
    added: Mapping[str, str],
    *,
    temporary: Collection[str],
    served: Collection[str],
    looping: Collection[str],
) -> Plan:
    """Check *added* beside the *existing* active redirects (both source to
    target; no source in both). *temporary* are the sources of either that
    are temporary, *served* the language prefixes the store has, *looping*
    the sources that loop before this write.

    With nothing added, *existing* is what a removal leaves, which is
    refused only if it makes a loop. One that was there before is no reason
    to refuse: with two of them, neither could be taken away first."""
    combined = {**existing, **added}
    graph = _Graph(combined, temporary=temporary, served=served)
    changed = {source: source for source in added}
    if errors := _problems(graph, added, changed):
        return Plan(errors=errors)

    moved: dict[str, str] = {}
    for source, target in existing.items():
        landing = normalise(target) or "/"
        step = graph.step(landing)
        if step is None or step[0] not in added or step[0] in temporary:
            continue
        final = lookup(combined, landing, served=served)
        if final is not None:
            moved[source] = with_query(final, urlsplit(target).query)

    after = _Graph({**combined, **moved}, temporary=temporary, served=served)
    # A row that moves is a change too: what it now leads through is told of
    # the new redirect that moved it.
    for source in moved:
        landing = normalise(existing[source]) or "/"
        changed[source] = answering(added, landing) or source
    errors = _problems(after, after.redirects, changed)
    for source, target in moved.items():
        if len(encode_target(target)) > TO_PATH_MAX_LENGTH:
            errors.setdefault(
                changed[source],
                gettext("The new address of %(source)s would be too long.")
                % {"source": source},
            )
    # Taking a redirect away can close a loop: one that was answering an
    # address under a language no longer does.
    if not errors and (
        source := next(
            (source for source in _looping(after) if source not in looping),
            None,
        )
    ):
        errors[next(iter(added), source)] = gettext(
            "%(source)s would then send visitors round in a loop. "
            "Change or switch off %(source)s first."
        ) % {"source": source}
    return Plan(errors=errors, moved=moved)


def served_prefixes() -> tuple[str, ...]:
    """The language prefixes the bound store's storefront has."""
    tenant = bound_tenant()
    return tuple(
        prefix
        for language in STOREFRONT_LOCALES
        if (prefix := storefront_locale_prefix(tenant, language))
    )


def lock() -> None:
    """Serialise this store's redirect writes until the transaction ends, so
    two saves cannot each pass the checks and make a loop together."""
    with db.connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"redirects:{db.connection.schema_name}"],
        )


def looping_redirects() -> list[str]:
    """The old addresses whose active redirect sends visitors round in a
    loop, in the languages the bound store serves now.

    No write here makes one. A change of the store's languages can: it
    changes which addresses a redirect answers and where it leads."""
    active = Redirect.objects.filter(is_active=True).order_by("from_path")
    return _looping(
        _Graph(
            dict(active.values_list("from_path", "to_path")),
            temporary=(),
            served=served_prefixes(),
        )
    )


def plan_rows(rows: list[Redirect]) -> Plan:
    """``plan`` for *rows*, new or edited, beside the other active ones."""
    others = Redirect.objects.filter(is_active=True).exclude(
        pk__in=[row.pk for row in rows if row.pk]
    )
    existing: dict[str, str] = {}
    temporary: set[str] = set()
    for source, target, permanent in others.values_list(
        "from_path", "to_path", "permanent"
    ):
        existing[source] = target
        if not permanent:
            temporary.add(source)
    added = {row.from_path: row.to_path for row in rows if row.is_active}
    temporary.update(
        row.from_path for row in rows if row.is_active and not row.permanent
    )
    return plan(
        existing,
        added,
        temporary=temporary,
        served=served_prefixes(),
        looping=looping_redirects(),
    )


def over_the_limit(adding: int) -> str | None:
    limit = settings.REDIRECTS_MAX_PER_STORE
    if Redirect.objects.count() + adding <= limit:
        return None
    return gettext("A store can have at most %(limit)d redirects.") % {
        "limit": limit
    }


def _refused(planned: Plan) -> ValidationError:
    return ValidationError(
        [
            ValidationError(message, code="redirect_loop_or_chain")
            for message in planned.errors.values()
        ]
    )


def _move(moved: Mapping[str, str]) -> None:
    rows = list(Redirect.objects.filter(from_path__in=moved))
    now = timezone.now()
    for row in rows:
        row.to_path = moved[row.from_path]
        row.updated_at = now
    Redirect.objects.bulk_update(rows, ["to_path", "updated_at"])


def _announce(paths: Collection[str]) -> None:
    """What a ``post_save`` per row would do, once for all of them."""
    if not paths:
        return
    schema = db.connection.schema_name
    if schema != get_public_schema_name():
        tenant_cache.bump_cache_generation(schema_name=schema)
    invalidation.mark_model_stale(Redirect)
    redirects_changed.send(sender=Redirect, paths=sorted(paths))


@transaction.atomic
def save_redirects(rows: list[Redirect]) -> int:
    """Save *rows*, new or edited, whose addresses are already in their
    stored forms; returns how many other redirects moved with them.

    All or nothing: raises ``ValidationError`` and writes nothing when one
    would make a loop or a chain, or the store is at its limit.
    """
    lock()
    new = [row for row in rows if row.pk is None]
    edited = [row for row in rows if row.pk is not None]
    if new and (message := over_the_limit(len(new))):
        raise ValidationError(message, code="too_many_redirects")
    planned = plan_rows(rows)
    if planned.errors:
        raise _refused(planned)
    # A renamed address changes what both names answer.
    renamed_from = Redirect.objects.filter(
        pk__in=[row.pk for row in edited]
    ).values_list("from_path", flat=True)
    paths = {*renamed_from, *(row.from_path for row in rows), *planned.moved}
    now = timezone.now()
    for row in edited:
        row.updated_at = now
    Redirect.objects.bulk_create(new)
    Redirect.objects.bulk_update(edited, _EDITABLE_FIELDS)
    _move(planned.moved)
    _announce(paths)
    return len(planned.moved)


@transaction.atomic
def switch_redirects(pks: Collection[int], *, on: bool) -> tuple[int, int]:
    """Switch the redirects of *pks* on or off, changing nothing else of
    them; returns how many changed and how many others moved."""
    lock()
    # Read under the lock: the rows the admin listed may be stale by now.
    rows = list(Redirect.objects.filter(pk__in=pks, is_active=not on))
    for row in rows:
        row.is_active = on
        row.updated_at = timezone.now()
    planned = plan_rows(rows)
    if planned.errors:
        raise _refused(planned)
    Redirect.objects.bulk_update(rows, ["is_active", "updated_at"])
    _move(planned.moved)
    _announce({*(row.from_path for row in rows), *planned.moved})
    return len(rows), len(planned.moved)


def _removal(pks: Collection[int]) -> Plan:
    """``plan`` for taking the redirects of *pks* away."""
    rows = list(Redirect.objects.filter(pk__in=pks))
    for row in rows:
        row.is_active = False
    return plan_rows(rows)


def check_removal(pks: Collection[int]) -> list[str]:
    """Why the redirects of *pks* cannot be deleted, if they cannot."""
    return list(_removal(pks).errors.values())


@transaction.atomic
def delete_redirects(pks: Collection[int]) -> int:
    """Delete the redirects of *pks* and return how many there were."""
    lock()
    planned = _removal(pks)
    if planned.errors:
        raise _refused(planned)
    rows = Redirect.objects.filter(pk__in=pks)
    paths = set(rows.values_list("from_path", flat=True))
    # Nothing references a redirect, so nothing has to cascade; a
    # ``delete()`` would announce every row by itself.
    deleted = rows._raw_delete(rows.db)
    _announce(paths)
    return deleted


@dataclass(frozen=True)
class ImportResult:
    """What pasting many lines did; with errors, nothing was written."""

    created: int = 0
    moved: int = 0
    #: (line number, or 0 for the whole paste; why)
    errors: list[tuple[int, str]] = field(default_factory=list)


def _read_line(line: str, hosts: Collection[str]) -> tuple[str, str]:
    parts = line.split()
    if len(parts) != 2:
        raise ValidationError(
            gettext("Write the old address, a space, and the new one."),
            code="invalid_line",
        )
    return read_source(parts[0], hosts), read_target(parts[1], hosts)


@dataclass(frozen=True)
class _Paste:
    added: dict[str, str]
    moved: dict[str, str]
    errors: list[tuple[int, str]]


def _read_paste(text: str, *, permanent: bool) -> _Paste:
    """What the ``old new`` lines of *text* would add, and every line that
    cannot be added."""
    numbered = [
        (number, line)
        for number, line in enumerate(text.splitlines(), start=1)
        if line.strip()
    ]
    # Before anything is read: the work grows with the lines.
    if message := over_the_limit(len(numbered)):
        return _Paste(added={}, moved={}, errors=[(0, message)])

    hosts = store_hosts()
    errors: list[tuple[int, str]] = []
    added: dict[str, str] = {}
    lines: dict[str, int] = {}
    for number, line in numbered:
        try:
            source, target = _read_line(line, hosts)
        except ValidationError as error:
            errors.append((number, " ".join(error.messages)))
            continue
        if source in lines:
            errors.append(
                (
                    number,
                    gettext("Line %(line)d has the same old address.")
                    % {"line": lines[source]},
                )
            )
            continue
        added[source] = target
        lines[source] = number

    taken = Redirect.objects.filter(from_path__in=added).values_list(
        "from_path", flat=True
    )
    for source in list(taken):
        errors.append(
            (
                lines[source],
                gettext(
                    "%(source)s is already redirected. Edit it in the list."
                )
                % {"source": source},
            )
        )
        del added[source]

    planned = plan_rows(
        [
            Redirect(from_path=source, to_path=target, permanent=permanent)
            for source, target in added.items()
        ]
    )
    errors += [
        (lines[source], message) for source, message in planned.errors.items()
    ]
    return _Paste(added=added, moved=planned.moved, errors=sorted(errors))


def check_paste(text: str, *, permanent: bool) -> list[tuple[int, str]]:
    """The lines of *text* that cannot be added, with why; line 0 is the
    paste as a whole."""
    return _read_paste(text, permanent=permanent).errors


@transaction.atomic
def import_redirects(text: str, *, permanent: bool) -> ImportResult:
    """Add one active redirect for each ``old new`` line of *text*, all or
    none."""
    lock()
    paste = _read_paste(text, permanent=permanent)
    if paste.errors:
        return ImportResult(errors=paste.errors)
    Redirect.objects.bulk_create(
        [
            Redirect(from_path=source, to_path=target, permanent=permanent)
            for source, target in paste.added.items()
        ]
    )
    _move(paste.moved)
    _announce({*paste.added, *paste.moved})
    return ImportResult(created=len(paste.added), moved=len(paste.moved))
