"""Who else has a document open in the editor.

A soft signal, not a lock: the editor sends a heartbeat naming the documents
it has open and gets back who else sent one for each of them recently, so it
can show "Maria is editing this page" before two people overwrite each other
(the draft's ``If-Match`` revision still decides, whatever this says).

An AI app that writes to a draft (or sends a heartbeat) is recorded under
its own keys, apart from people's, so neither replaces nor ends the other
and the person's own editor sees their app too. Its record lapses on its own
after ``BUILDER_AGENT_PRESENCE_TTL_SECONDS``.

Everything lives in the cache, under the active schema (the cache key
function puts the store first, so a heartbeat on one store is invisible on
another), and expires on its own:

- ``builder:presence:who:<document>:<staff id>``: ``{name, since}``, for
  ``BUILDER_PRESENCE_TTL_SECONDS``; the one record that says a person is
  here. ``since`` survives a heartbeat and starts again after a lapse.
- ``builder:presence:on:<document>``: the Redis set of staff ids to look at,
  so listing a document never scans the keyspace. A member whose record has
  expired is dropped the next time the document is read.
- ``builder:presence:open:<staff id>``: the documents that person's last
  heartbeat named, so the next heartbeat (or a sign-out) can let go of the
  ones no longer open. Never touched by an AI app.
- ``builder:presence:app:<document>:<member>``: ``{id, name, since, agent}``,
  for ``BUILDER_AGENT_PRESENCE_TTL_SECONDS``; the one record that says an AI
  app is here. ``<member>`` is ``<staff id>:<sha256[:32]>``.
- ``builder:presence:apps:<document>``: the Redis set of AI app members to
  look at. Expired members are dropped on read like people's.
"""

from __future__ import annotations

import hashlib
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext as _

from builder.errors import DocumentInvalid, Issue
from builder.models import kind_of_key


def _agent_member(staff: int, agent: str) -> str:
    digest = hashlib.sha256(agent.encode("utf-8")).hexdigest()[:32]
    return f"{staff}:{digest}"


def _who_key(document: str, staff: int | str) -> str:
    return f"builder:presence:who:{document}:{staff}"


def _on_key(document: str) -> str:
    return f"builder:presence:on:{document}"


def _open_key(staff: int) -> str:
    return f"builder:presence:open:{staff}"


def _app_key(document: str, member: str) -> str:
    return f"builder:presence:app:{document}:{member}"


def _apps_key(document: str) -> str:
    return f"builder:presence:apps:{document}"


def _validated(documents: list[str]) -> list[str]:
    unique = list(dict.fromkeys(documents))
    problems = [
        Issue(
            path=f"/documents/{index}",
            code="invalid_key",
            message=_("%(key)s is not a document key.") % {"key": key},
        )
        for index, key in enumerate(unique)
        if kind_of_key(key) is None
    ]
    if len(unique) > settings.BUILDER_PRESENCE_MAX_DOCUMENTS:
        problems.append(
            Issue(
                path="/documents",
                code="too_many_documents",
                message=_("A heartbeat can name at most %(limit)s documents.")
                % {"limit": settings.BUILDER_PRESENCE_MAX_DOCUMENTS},
            )
        )
    if problems:
        raise DocumentInvalid(problems)
    return unique


def _other_people(
    document: str, exclude_staff: int | None
) -> list[dict[str, Any]]:
    ids = cache.set_members(_on_key(document))
    if exclude_staff is not None:
        ids = ids - {str(exclude_staff)}
    if not ids:
        return []
    records = cache.get_many([_who_key(document, staff) for staff in ids])
    present = []
    lapsed = []
    for staff in ids:
        record = records.get(_who_key(document, staff))
        if record is None:
            lapsed.append(staff)
        else:
            present.append(
                {
                    "id": int(staff),
                    "name": record["name"],
                    "since": record["since"],
                    "agent": None,
                }
            )
    cache.remove_from_set(_on_key(document), lapsed)
    return present


def _other_apps(
    document: str, exclude_member: str | None
) -> list[dict[str, Any]]:
    members = cache.set_members(_apps_key(document))
    if exclude_member is not None:
        members = members - {exclude_member}
    if not members:
        return []
    records = cache.get_many([_app_key(document, member) for member in members])
    present = []
    lapsed = []
    for member in members:
        record = records.get(_app_key(document, member))
        if record is None:
            lapsed.append(member)
        else:
            present.append(
                {
                    "id": record["id"],
                    "name": record["name"],
                    "since": record["since"],
                    "agent": record["agent"],
                }
            )
    cache.remove_from_set(_apps_key(document), lapsed)
    return present


def _others(
    document: str,
    *,
    exclude_staff: int | None,
    exclude_app: str | None,
) -> list[dict[str, Any]]:
    """Who else is on *document*: ``[{id, name, since, agent}]``, oldest
    first. Members whose record has lapsed are dropped from their set here."""
    present = [
        *_other_people(document, exclude_staff),
        *_other_apps(document, exclude_app),
    ]
    return sorted(
        present,
        key=lambda entry: (entry["since"], entry["id"], entry["agent"] or ""),
    )


def _leave(staff: int, documents: list[str]) -> None:
    for key in documents:
        cache.delete(_who_key(key, staff))
        cache.remove_from_set(_on_key(key), [str(staff)])
    cache.remove_from_set(_open_key(staff), documents)


def record_agent(*, staff: int, name: str, agent: str, document: str) -> None:
    """Record that *staff*'s AI app *agent* just wrote to *document*.

    Stored under its own ``(staff, agent)`` key for
    ``BUILDER_AGENT_PRESENCE_TTL_SECONDS`` without touching *staff*'s own
    record or open-document list. ``since`` survives repeated writes and
    starts again after a lapse.
    """
    member = _agent_member(staff, agent)
    ttl = settings.BUILDER_AGENT_PRESENCE_TTL_SECONDS
    now = timezone.now().isoformat()
    held = cache.get(_app_key(document, member))
    cache.set(
        _app_key(document, member),
        {
            "id": staff,
            "name": name,
            "since": held["since"] if held else now,
            "agent": agent,
        },
        ttl,
    )
    cache.add_to_set(_apps_key(document), [member], ttl * 2)


def heartbeat(
    *,
    staff: int,
    name: str,
    documents: list[str],
    agent: str | None,
) -> dict[str, list[dict[str, Any]]]:
    """Record that *staff* (or their AI app *agent*) has *documents* open and
    answer who else has each: ``{document: [{id, name, since, agent}]}``,
    the caller's own entry left out. A person's heartbeat still lists their
    own AI apps, and an AI app's heartbeat never touches the person's open
    documents."""
    keys = _validated(documents)
    now = timezone.now().isoformat()
    answer: dict[str, list[dict[str, Any]]] = {}
    if agent is None:
        ttl = settings.BUILDER_PRESENCE_TTL_SECONDS
        _leave(staff, sorted(cache.set_members(_open_key(staff)) - set(keys)))
        held = cache.get_many([_who_key(key, staff) for key in keys])
        for key in keys:
            record = held.get(_who_key(key, staff))
            cache.set(
                _who_key(key, staff),
                {"name": name, "since": record["since"] if record else now},
                ttl,
            )
            cache.add_to_set(_on_key(key), [str(staff)], ttl * 2)
            answer[key] = _others(key, exclude_staff=staff, exclude_app=None)
        if keys:
            cache.add_to_set(_open_key(staff), keys, ttl * 2)
        return answer

    member = _agent_member(staff, agent)
    ttl = settings.BUILDER_AGENT_PRESENCE_TTL_SECONDS
    held = cache.get_many([_app_key(key, member) for key in keys])
    for key in keys:
        record = held.get(_app_key(key, member))
        cache.set(
            _app_key(key, member),
            {
                "id": staff,
                "name": name,
                "since": record["since"] if record else now,
                "agent": agent,
            },
            ttl,
        )
        cache.add_to_set(_apps_key(key), [member], ttl * 2)
        answer[key] = _others(key, exclude_staff=None, exclude_app=member)
    return answer


def leave(staff: int) -> None:
    """*staff* closed the editor: they are no longer on any document."""
    _leave(staff, sorted(cache.set_members(_open_key(staff))))
