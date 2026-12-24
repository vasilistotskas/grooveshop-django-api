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
the staff member, by id.
"""

from __future__ import annotations

import logging
import secrets
from typing import Final, Literal, overload

from django.core.cache import cache

from core.cache_backend import STRICT_NAMESPACE

logger = logging.getLogger(__name__)

#: The tickets this platform mints. Add a purpose here, never an ad hoc
#: string at a call site.
WEBSOCKET: Final = "ws"
BUILDER_EDITOR: Final = "builder-editor"

#: What a ticket of each purpose names.
PURPOSES: dict[str, type] = {WEBSOCKET: str, BUILDER_EDITOR: int}


def _key(purpose: str, ticket: str) -> str:
    if purpose not in PURPOSES:
        raise ValueError(f"unknown ticket purpose: {purpose!r}")
    return f"{STRICT_NAMESPACE}ticket:{purpose}:{ticket}"


@overload
def mint(purpose: Literal["ws"], names: str, ttl_seconds: int) -> str: ...
@overload
def mint(
    purpose: Literal["builder-editor"], names: int, ttl_seconds: int
) -> str: ...
def mint(purpose: str, names: int | str, ttl_seconds: int) -> str:
    """A new ticket naming *names*, valid for *ttl_seconds*."""
    ticket = secrets.token_urlsafe(32)
    cache.set(_key(purpose, ticket), names, ttl_seconds)
    return ticket


@overload
def spend(purpose: Literal["ws"], ticket: str) -> str | None: ...
@overload
def spend(purpose: Literal["builder-editor"], ticket: str) -> int | None: ...
def spend(purpose: str, ticket: str) -> int | str | None:
    """Who a ticket names, deleting it in the same round trip; ``None``
    when there is no such ticket (unknown, expired, already spent)."""
    value = cache.getdel(_key(purpose, ticket))
    if value is None:
        return None
    if type(value) is not PURPOSES[purpose]:
        logger.warning("Ticket for %s holds a value of another kind", purpose)
        return None
    return value
