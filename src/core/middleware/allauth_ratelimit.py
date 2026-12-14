"""
Rate limiting middleware for django-allauth headless endpoints.

DRF throttling only applies to /api/v1/ views. The /_allauth/ headless
endpoints bypass DRF entirely, so we need a separate rate limiter.
Uses Django's Redis cache for counters (already configured in settings).

**A Redis outage refuses, it never lifts the limit** (the rule beside
``core.cache_backend.STRICT_KEY_PREFIXES``). The counters live under
``STRICT_NAMESPACE``, and ``count_in_window`` raises on an unreachable
Redis; the request is answered by ``core.middleware.strict_cache``: 503
``temporarily_unavailable`` in allauth's error envelope, the same answer
allauth's own limits get when they raise inside its views.
"""

import hashlib
import logging
from collections.abc import Callable

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse

from core.cache_backend import REDIS_UNAVAILABLE, STRICT_NAMESPACE
from core.client_ip import client_ip_or_peer, rate_limit_network
from core.middleware.strict_cache import unavailable_response

logger = logging.getLogger(__name__)

# (path_prefix, per_minute, per_hour) — None means unlimited
_ALLAUTH_RATE_LIMITS: list[tuple[str, int | None, int | None]] = [
    ("/_allauth/app/v1/auth/login", 10, 60),
    ("/_allauth/app/v1/auth/signup", 5, 20),
    ("/_allauth/app/v1/auth/password/request", 5, 10),
    ("/_allauth/app/v1/auth/password/reset", 5, 20),
    ("/_allauth/app/v1/auth/code/request", 5, 10),
    ("/_allauth/app/v1/auth/code/resend", 3, 10),
    ("/_allauth/app/v1/auth/code/confirm", 10, 30),
    ("/_allauth/app/v1/auth/2fa/authenticate", 10, 30),
    ("/_allauth/app/v1/auth/2fa/reauthenticate", 10, 30),
    ("/_allauth/app/v1/auth/reauthenticate/code/request", 5, 10),
    ("/_allauth/app/v1/auth/reauthenticate/code/resend", 3, 10),
    ("/_allauth/app/v1/auth/reauthenticate/code/confirm", 10, 30),
    ("/_allauth/app/v1/auth/email/verify", 10, 30),
]


def _client_key(request: HttpRequest) -> str:
    """Return a stable, non-reversible identifier for the requesting client.

    The same address ``UserAccountAdapter.get_client_ip`` uses:
    ``core.client_ip.client_ip_or_peer`` — the edge-proven visitor, else the
    peer Traefik saw, else ``REMOTE_ADDR``.

    It used to be ``X-Real-IP`` unconditionally. On the SSR path the Nuxt
    proxy fills that from the incoming ``CF-Connecting-IP``, which a caller
    sending the login straight to a node IP chooses freely: a fresh
    login-throttle bucket per attempt.
    """
    network = rate_limit_network(client_ip_or_peer(request))
    return hashlib.sha256(network.encode()).hexdigest()[:32]


def _is_rate_limited(cache_key: str, limit: int, window_seconds: int) -> bool:
    """
    Fixed-window counter: the window starts at the first request.
    Returns True when the request should be blocked.

    ``count_in_window`` increments and sets the expiry in one Redis
    script, so concurrent requests each get their own number and the
    key can never be left without an expiry. It raises
    ``REDIS_UNAVAILABLE`` when Redis cannot be reached, and the caller
    refuses the request (see the module docstring).
    """
    return cache.count_in_window(cache_key, window_seconds) > limit


class AllAuthRateLimitMiddleware:
    """
    Rate limit the allauth headless API endpoints.

    Only POST/PUT/PATCH requests are rate-limited (reads are harmless).
    Skips when DEBUG=True or DISABLE_CACHE=True (test environments).
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response
        self.disabled = getattr(settings, "DEBUG", False) or getattr(
            settings, "DISABLE_CACHE", False
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not self.disabled and request.method in ("POST", "PUT", "PATCH"):
            try:
                response = self._check_rate_limit(request)
            except REDIS_UNAVAILABLE as exc:
                return unavailable_response(request, exc)
            if response is not None:
                return response
        return self.get_response(request)

    def _check_rate_limit(self, request: HttpRequest) -> HttpResponse | None:
        path = request.path_info

        for path_prefix, per_minute, per_hour in _ALLAUTH_RATE_LIMITS:
            if not path.startswith(path_prefix):
                continue

            client = _client_key(request)
            # Explicit schema prefix on the cache key gives defence in
            # depth — tenant scoping must NOT depend on KEY_FUNCTION
            # alone. Two tenants behind
            # a NAT will share an IP, but with the schema in the key
            # they cannot exhaust each other's quota.
            schema = getattr(connection, "schema_name", "public") or "public"
            # Under the strict namespace: the cache never answers these
            # from a failing Redis (``core.cache_backend.STRICT_KEY_PREFIXES``).
            cache_prefix = (
                f"{STRICT_NAMESPACE}allauth_rl:{schema}:"
                f"{path_prefix.replace('/', '_')}"
            )

            if per_minute and _is_rate_limited(
                f"{cache_prefix}:min:{client}", per_minute, 60
            ):
                logger.warning(
                    "AllAuth rate limit (per-minute) hit",
                    extra={"path": path, "client_hash": client[:8]},
                )
                return self._too_many_requests()

            if per_hour and _is_rate_limited(
                f"{cache_prefix}:hr:{client}", per_hour, 3600
            ):
                logger.warning(
                    "AllAuth rate limit (per-hour) hit",
                    extra={"path": path, "client_hash": client[:8]},
                )
                return self._too_many_requests()

            break  # matched — no need to check further rules

        return None

    @staticmethod
    def _too_many_requests() -> JsonResponse:
        return JsonResponse(
            {
                "status": 429,
                "errors": [
                    {
                        "code": "too_many_requests",
                        "message": "Too many requests. Please try again later.",
                    }
                ],
            },
            status=429,
        )
