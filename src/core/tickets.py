"""Single-use tickets: a random key that names someone once.

A client that cannot send its credentials where it is going (a WebSocket
URL, a redirect into another host) first fetches a ticket over an
authenticated request and presents THAT. The ticket is 256 random bits
stored in Redis under the active schema, for a short time, and **spent
atomically**: ``GETDEL`` reads and deletes in one round trip, so of two
requests with one ticket exactly one gets who it names and the other nothing,
and an intercepted ticket is worthless after its first use.

Every ticket lives under ``STRICT_NAMESPACE`` (``core.cache_backend``): a miss here
switches a security control off, so an unreachable Redis raises instead of
failing open (a lost ``set`` would hand out a ticket nobody can redeem, a
lost ``GETDEL`` would leave one redeemable). The cache key function puts the
schema in front, so a ticket minted on one store finds nothing on another.

``purpose`` keeps the tickets of different uses apart: a WebSocket ticket
can never be spent as a page builder one. It also says what a ticket names: a
WebSocket ticket one login, by the digest of its API token, so the socket ends
with that login and with no other of the same customer; a page builder ticket
the sign-in it came from (``StaffSignIn``): the staff member, their admin session
and the hash it was checked against, so the ticket ends when that sign-in does.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, Final, Literal, overload

from django.core.cache import cache

from core.cache_backend import STRICT_NAMESPACE

logger = logging.getLogger(__name__)

#: The tickets this platform mints. Add a purpose here, never an ad hoc
#: string at a call site.
WEBSOCKET: Final = "ws"
BUILDER_EDITOR: Final = "builder-editor"

PURPOSES: Final = frozenset({WEBSOCKET, BUILDER_EDITOR})


@dataclass(frozen=True, slots=True)
class StaffSignIn:
    """A staff member as they were signed in when a ticket was minted."""

    staff_id: int
    #: ``get_session_auth_hash`` then: it changes with the password and with
    #: the authenticator app, also when the session that changed them goes on.
    #: Whoever spends the ticket compares it.
    auth_hash: str = field(repr=False)
    #: The admin session, which must still sign them in.
    session_key: str = field(repr=False)


def _stored(purpose: str, names: str | StaffSignIn) -> Any:
    """*names* as the cache keeps it: plain values, never a class, which
    another release may not have."""
    match purpose, names:
        case "ws", str():
            return names
        case "builder-editor", StaffSignIn():
            return (names.staff_id, names.auth_hash, names.session_key)
    raise TypeError(f"a {purpose!r} ticket does not name {type(names)!r}")


def _named(purpose: str, value: Any) -> str | StaffSignIn | None:
    """What a stored *value* names, or None for a value of another shape."""
    match purpose, value:
        case "ws", str():
            return value
        case "builder-editor", (
            staff_id,
            str(auth_hash),
            str(session_key),
        ) if type(staff_id) is int:
            return StaffSignIn(staff_id, auth_hash, session_key)
    return None


def _moved_key(session_key: str) -> str:
    return f"{STRICT_NAMESPACE}ticket-session:{session_key}"


def session_moved(former: str, session_key: str, ttl_seconds: int) -> None:
    """The session under *former* goes on under *session_key*: note it for as
    long as a ticket that names it can live. A ticket is found by its own
    random key alone, so it cannot be changed in place."""
    cache.set(_moved_key(former), session_key, ttl_seconds)


def session_now(session_key: str) -> str:
    """The key that a ticket's session has by now."""
    while moved := cache.get(_moved_key(session_key)):
        session_key = moved
    return session_key


def _key(purpose: str, ticket: str) -> str:
    if purpose not in PURPOSES:
        raise ValueError(f"unknown ticket purpose: {purpose!r}")
    return f"{STRICT_NAMESPACE}ticket:{purpose}:{ticket}"


@overload
def mint(purpose: Literal["ws"], names: str, ttl_seconds: int) -> str: ...
@overload
def mint(
    purpose: Literal["builder-editor"], names: StaffSignIn, ttl_seconds: int
) -> str: ...
def mint(purpose: str, names: str | StaffSignIn, ttl_seconds: int) -> str:
    """A new ticket naming *names*, valid for *ttl_seconds*."""
    ticket = secrets.token_urlsafe(32)
    key = _key(purpose, ticket)
    cache.set(key, _stored(purpose, names), ttl_seconds)
    return ticket


@overload
def spend(purpose: Literal["ws"], ticket: str) -> str | None: ...
@overload
def spend(
    purpose: Literal["builder-editor"], ticket: str
) -> StaffSignIn | None: ...
def spend(purpose: str, ticket: str) -> str | StaffSignIn | None:
    """Who a ticket names, deleting it in the same round trip; ``None``
    when there is no such ticket (unknown, expired, already spent)."""
    value = cache.getdel(_key(purpose, ticket))
    if value is None:
        return None
    named = _named(purpose, value)
    if named is None:
        logger.warning("Ticket for %s holds a value of another kind", purpose)
    return named
