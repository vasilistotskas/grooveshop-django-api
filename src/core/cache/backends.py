"""The caches a surface's purge reaches, and what a failure there means for
the next purge."""

from __future__ import annotations

from enum import Enum, StrEnum, auto

import requests

from core.retry import is_permanent_http_failure


class Backend(StrEnum):
    DJANGO = "django"
    NUXT = "nuxt"
    GATEWAY = "gateway"


class PurgeFailure(Enum):
    #: This deployment has no such backend, so nothing there is stale.
    UNCONFIGURED = auto()
    #: Asking again gets the same answer (a wrong token, a store with no
    #: primary domain, a bug).
    REFUSED = auto()
    #: It answered, and a later purge can succeed.
    UNAVAILABLE = auto()
    #: Nothing answered. A later purge can succeed, and asking again now
    #: waits out the same time-out.
    NO_ANSWER = auto()


#: The failures a later purge can make up for.
MAY_PASS = frozenset({PurgeFailure.UNAVAILABLE, PurgeFailure.NO_ANSWER})

#: The error of a request not made, the backend having given no answer.
NOT_ASKED = "not asked: an earlier request of this purge got no answer"


def request_failure(exc: requests.RequestException) -> PurgeFailure:
    if isinstance(exc, requests.ConnectionError | requests.Timeout):
        return PurgeFailure.NO_ANSWER
    if is_permanent_http_failure(exc):
        return PurgeFailure.REFUSED
    return PurgeFailure.UNAVAILABLE
