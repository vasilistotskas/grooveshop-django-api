"""Every write of a store's redirects that can change where one leads.

The active redirects never form a loop or a chain: a target that is itself
redirected is refused, and a redirect from an address that others lead to
moves those to its own target in the same save.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils.translation import gettext

from redirects.addresses import read_source, read_target
from redirects.models import TO_PATH_MAX_LENGTH, Redirect
from redirects.paths import (
    answering,
    landings,
    lookup,
    normalise,
    with_query,
)


@dataclass(frozen=True)
class Plan:
    """What adding redirects to the active ones would do, by source."""

    #: Why a new redirect is refused.
    errors: dict[str, str] = field(default_factory=dict)
    #: Existing redirects that move to a new target.
    moved: dict[str, str] = field(default_factory=dict)


def _followed(
    redirects: Mapping[str, str], source: str, target: str
) -> str | None:
    """Why ``source -> target`` cannot be active among *redirects*, which
    include it: its target is redirected again."""
    for landing in landings(source, target):
        final = lookup(redirects, landing)
        if final is None:
            continue
        seen = {source}
        address = landing
        while (step := lookup(redirects, address)) is not None:
            if address in seen:
                return gettext(
                    "%(source)s would send visitors round in a loop."
                ) % {"source": source}
            seen.add(address)
            final = step
            address = normalise(step) or "/"
        return gettext(
            "%(address)s is itself redirected, to %(final)s. Lead there "
            "instead."
        ) % {"address": landing, "final": unquote(final)}
    return None


def plan(existing: Mapping[str, str], added: Mapping[str, str]) -> Plan:
    """Check *added* beside the *existing* active redirects (both source to
    target; no source in both)."""
    combined = {**existing, **added}
    errors = {
        source: message
        for source, target in added.items()
        if (message := _followed(combined, source, target)) is not None
    }
    if errors:
        return Plan(errors=errors)

    moved: dict[str, str] = {}
    #: The new source each existing redirect now lands on, in any language.
    because: dict[str, str] = {}
    for source, target in existing.items():
        for landing in landings(source, target):
            if (new_source := answering(added, landing)) is not None:
                because.setdefault(source, new_source)
        if (final := lookup(added, normalise(target) or "/")) is not None:
            moved[source] = with_query(final, urlsplit(target).query)

    after = {**combined, **moved}
    for source, new_source in because.items():
        target = after[source]
        message = _followed(after, source, target)
        if message is None and len(target) > TO_PATH_MAX_LENGTH:
            message = gettext("The new address would be too long.")
        if message is not None:
            errors[new_source] = gettext(
                "%(source)s already leads here and cannot follow: %(reason)s"
            ) % {"source": source, "reason": message}
    return Plan(errors=errors, moved=moved)


def lock() -> None:
    """Serialise this store's redirect writes until the transaction ends, so
    two saves cannot each pass the checks and make a loop together."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"redirects:{connection.schema_name}"],
        )


def active_redirects(*, excluding: int | None = None) -> dict[str, str]:
    rows = Redirect.objects.filter(is_active=True)
    if excluding is not None:
        rows = rows.exclude(pk=excluding)
    return dict(rows.values_list("from_path", "to_path"))


def over_the_limit(adding: int) -> str | None:
    limit = settings.REDIRECTS_MAX_PER_STORE
    if Redirect.objects.count() + adding <= limit:
        return None
    return gettext("A store can have at most %(limit)d redirects.") % {
        "limit": limit
    }


def _move(moved: Mapping[str, str]) -> None:
    for row in Redirect.objects.filter(from_path__in=moved):
        row.to_path = moved[row.from_path]
        row.save(update_fields=["to_path", "updated_at"])


@transaction.atomic
def save_redirects(rows: list[Redirect]) -> int:
    """Save *rows*, new or edited, whose addresses are already in their
    stored forms; returns how many other redirects moved with them.

    All or nothing: raises ``ValidationError`` and writes nothing when one
    would make a loop or a chain, or the store is at its limit.
    """
    lock()
    adding = sum(row.pk is None for row in rows)
    if adding and (message := over_the_limit(adding)):
        raise ValidationError(message, code="too_many_redirects")
    existing = dict(
        Redirect.objects.filter(is_active=True)
        .exclude(pk__in=[row.pk for row in rows if row.pk])
        .values_list("from_path", "to_path")
    )
    planned = plan(
        existing,
        {row.from_path: row.to_path for row in rows if row.is_active},
    )
    if planned.errors:
        raise ValidationError(
            [
                ValidationError(message, code="redirect_loop_or_chain")
                for message in planned.errors.values()
            ]
        )
    for row in rows:
        row.save()
    _move(planned.moved)
    return len(planned.moved)


@dataclass(frozen=True)
class ImportResult:
    """What pasting many lines did; with errors, nothing was written."""

    created: int = 0
    moved: int = 0
    #: (line number, or 0 for the whole paste; why)
    errors: list[tuple[int, str]] = field(default_factory=list)


def _read_line(line: str) -> tuple[str, str]:
    parts = line.split()
    if len(parts) != 2:
        raise ValidationError(
            gettext("Write the old address, a space, and the new one."),
            code="invalid_line",
        )
    return read_source(parts[0]), read_target(parts[1])


@dataclass(frozen=True)
class _Paste:
    added: dict[str, str]
    moved: dict[str, str]
    errors: list[tuple[int, str]]


def _read_paste(text: str) -> _Paste:
    """What the ``old new`` lines of *text* would add, and every line that
    cannot be added."""
    errors: list[tuple[int, str]] = []
    added: dict[str, str] = {}
    lines: dict[str, int] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            source, target = _read_line(line)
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

    if message := over_the_limit(len(added)):
        errors.append((0, message))
    planned = plan(active_redirects(), added)
    errors += [
        (lines[source], message) for source, message in planned.errors.items()
    ]
    return _Paste(added=added, moved=planned.moved, errors=sorted(errors))


def check_paste(text: str) -> list[tuple[int, str]]:
    """The lines of *text* that cannot be added, with why; line 0 is the
    paste as a whole."""
    return _read_paste(text).errors


@transaction.atomic
def import_redirects(text: str, *, permanent: bool) -> ImportResult:
    """Add one active redirect for each ``old new`` line of *text*, all or
    none."""
    lock()
    paste = _read_paste(text)
    if paste.errors:
        return ImportResult(errors=paste.errors)
    for source, target in paste.added.items():
        Redirect.objects.create(
            from_path=source, to_path=target, permanent=permanent
        )
    _move(paste.moved)
    return ImportResult(created=len(paste.added), moved=len(paste.moved))
