"""The caches a surface's purge reaches, and what a failure there means."""

from __future__ import annotations

from enum import Enum, StrEnum, auto

import requests
from urllib3.exceptions import NewConnectionError

from core.retry import is_permanent_http_failure


class Backend(StrEnum):
    DJANGO = "django"
    NUXT = "nuxt"
    GATEWAY = "gateway"


class PurgeFailure(Enum):
    #: This deployment has no such backend, so nothing there is stale.
    UNCONFIGURED = auto()
    #: Asking again gets the same answer (a wrong token, an answer that
    #: cannot be read, a store with no primary domain, a bug).
    REFUSED = auto()
    #: A later purge can succeed.
    MAY_PASS = auto()
    #: As ``MAY_PASS``, and nothing listens there now: no request of the
    #: same purge would get through.
    NO_CONNECTION = auto()


def request_failure(exc: requests.RequestException) -> PurgeFailure:
    # ``requests`` raises one ``ConnectionError`` for a connection refused and
    # for one that broke later; urllib3's reason tells them apart. A read
    # time-out is neither: the backend is there, and may still finish.
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    if isinstance(exc, requests.ConnectTimeout) or isinstance(
        reason, NewConnectionError
    ):
        return PurgeFailure.NO_CONNECTION
    # A ``ValueError`` as well: a body that cannot be read, an invalid URL.
    if isinstance(exc, ValueError) or is_permanent_http_failure(exc):
        return PurgeFailure.REFUSED
    return PurgeFailure.MAY_PASS
