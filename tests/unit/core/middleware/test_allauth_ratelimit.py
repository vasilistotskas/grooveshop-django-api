"""The allauth rate limiter, with Redis up and with Redis down.

With Redis unreachable the limits must not lift: the 2FA and login-code
routes would lose their per-address bound exactly when someone can make
Redis slow. The middleware refuses with ``core.middleware.strict_cache``'s
503 instead, in allauth's envelope.
"""

from __future__ import annotations

import ipaddress
import json
import uuid
from unittest.mock import MagicMock

import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from rest_framework import status

from core.cache_backend import STRICT_NAMESPACE
from core.middleware import allauth_ratelimit, strict_cache
from core.middleware.allauth_ratelimit import AllAuthRateLimitMiddleware
from tests.utils.redis import stopped_cache

TWO_FACTOR = "/_allauth/app/v1/auth/2fa/authenticate"
LOGIN = "/_allauth/app/v1/auth/login"


def _middleware(get_response=None) -> AllAuthRateLimitMiddleware:
    middleware = AllAuthRateLimitMiddleware(
        get_response or (lambda request: HttpResponse("view"))
    )
    # The suite runs with DISABLE_CACHE, which switches the counting off.
    middleware.disabled = False
    return middleware


def _post(path: str, address: str = "203.0.113.7"):
    return RequestFactory().post(path, REMOTE_ADDR=address)


@pytest.fixture(autouse=True)
def _fresh_burst(monkeypatch):
    original = strict_cache._refused
    monkeypatch.setattr(
        strict_cache,
        "_refused",
        type(original)(
            original._message, level=original._level, target=original._logger
        ),
    )


class TestRedisDown:
    def test_a_limited_route_is_refused_with_a_coded_503(self, monkeypatch):
        monkeypatch.setattr(allauth_ratelimit, "cache", stopped_cache())
        view = MagicMock(return_value=HttpResponse("view"))

        response = _middleware(view)(_post(TWO_FACTOR))

        assert response.status_code == 503
        body = json.loads(response.content)
        assert body["status"] == 503
        assert [error["code"] for error in body["errors"]] == [
            "temporarily_unavailable"
        ]
        view.assert_not_called()

    def test_the_refusal_is_logged_as_an_error(self, monkeypatch, caplog):
        monkeypatch.setattr(allauth_ratelimit, "cache", stopped_cache())

        with caplog.at_level("ERROR", logger=strict_cache.__name__):
            _middleware()(_post(LOGIN))

        assert any("REFUSED" in r.getMessage() for r in caplog.records)

    def test_a_route_without_a_limit_is_not_counted(self, monkeypatch):
        monkeypatch.setattr(allauth_ratelimit, "cache", stopped_cache())

        response = _middleware()(_post("/_allauth/app/v1/auth/session"))

        assert response.content == b"view"


class TestRedisUp:
    @pytest.mark.parametrize(
        ("path", "per_minute"),
        [
            ("/_allauth/app/v1/auth/reauthenticate/code/request", 5),
            ("/_allauth/app/v1/auth/reauthenticate/code/resend", 3),
            ("/_allauth/app/v1/auth/reauthenticate/code/confirm", 10),
        ],
    )
    def test_the_reauthentication_code_routes_are_limited_per_address(
        self, path, per_minute
    ):
        middleware = _middleware()
        address = str(ipaddress.IPv6Address(uuid.uuid4().int))
        allowed = [
            middleware(_post(path, address)).status_code
            for _ in range(per_minute)
        ]

        response = middleware(_post(path, address))

        assert allowed == [status.HTTP_200_OK] * per_minute
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    def test_an_ipv6_caller_counts_by_its_64(self):
        middleware = _middleware()
        network = ipaddress.IPv6Address(uuid.uuid4().int & ~((1 << 64) - 1))
        addresses = [str(network + host) for host in range(1, 12)]

        statuses = [
            middleware(_post(TWO_FACTOR, address)).status_code
            for address in addresses
        ]

        assert statuses == [status.HTTP_200_OK] * 10 + [
            status.HTTP_429_TOO_MANY_REQUESTS
        ]

    def test_the_counters_are_strict_keys(self, monkeypatch):
        counted: list[str] = []

        class _Recorder:
            def count_in_window(self, key, timeout):
                counted.append(key)
                return 1

        monkeypatch.setattr(allauth_ratelimit, "cache", _Recorder())

        _middleware()(_post(TWO_FACTOR))

        assert counted
        assert all(key.startswith(STRICT_NAMESPACE) for key in counted)

    def test_the_limit_refuses_once_spent(self):
        middleware = _middleware()
        # A fresh address per run: the counters live in the suite's Redis
        # and outlast the test by their window.
        address = str(ipaddress.IPv6Address(uuid.uuid4().int))
        allowed = [
            middleware(_post(TWO_FACTOR, address)).status_code
            for _ in range(10)
        ]

        response = middleware(_post(TWO_FACTOR, address))

        assert allowed == [status.HTTP_200_OK] * 10
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert json.loads(response.content)["errors"][0]["code"] == (
            "too_many_requests"
        )
