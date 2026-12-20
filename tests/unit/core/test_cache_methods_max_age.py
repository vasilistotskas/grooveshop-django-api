"""``cache_methods(None, ...)`` with caching on keeps a response for the
``max-age`` it states and refuses one without it.

``test_requires_max_age.py`` exercises ``requires_max_age`` on its own;
these tests decorate a view with ``cache_methods(None, methods=["get"])``
under ``caching_on`` and drive it through ``APIRequestFactory`` against
the test suite's real Redis cache backend.
"""

from __future__ import annotations

import time

import pytest
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured
from django.utils.cache import get_cache_key, patch_cache_control
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from core.utils.views import cache_methods, response_cache_key_prefix

pytestmark = pytest.mark.usefixtures("caching_on")


@pytest.fixture(autouse=True)
def _clear_default_cache():
    caches["default"].clear()


def _make_probe_view(name: str, *, max_age: int | None, timeout=None):
    """Build a probe APIView decorated with ``cache_methods(timeout, ...)``.

    Each call increments an internal counter and returns it as
    ``{"calls": n}``, setting ``Cache-Control: max-age=<max_age>`` when
    ``max_age`` is not ``None``.
    """
    calls = 0

    class _ProbeView(APIView):
        authentication_classes = []
        permission_classes = [AllowAny]

        def get(self, request):
            nonlocal calls
            calls += 1
            response = Response({"calls": calls})
            if max_age is not None:
                patch_cache_control(response, max_age=max_age)
            return response

    _ProbeView.__name__ = name
    _ProbeView.__qualname__ = name
    _ProbeView.get.__qualname__ = f"{name}.get"
    return cache_methods(timeout, methods=["get"])(_ProbeView)


def _call(view_cls, path: str):
    request = APIRequestFactory().get(path)
    response = view_cls.as_view()(request)
    response.render()
    return request, response


def test_response_without_max_age_is_refused():
    probe = _make_probe_view("NoMaxAgeProbeView", max_age=None)

    with pytest.raises(
        ImproperlyConfigured,
        match=(
            r"^NoMaxAgeProbeView\.get is cached for the max-age it states "
            r"\(cache_methods\(None, \.\.\.\)\) and returned a response "
            r"without one: set Cache-Control max-age on it\.$"
        ),
    ):
        _call(probe, "/probe/no-max-age/")


def test_response_with_max_age_is_cached_for_its_lifetime():
    probe = _make_probe_view("TwoSecondProbeView", max_age=2)
    path = "/probe/two-second/"
    prefix = response_cache_key_prefix("TwoSecondProbeView", "get")

    request, first = _call(probe, path)
    assert first.status_code == 200
    assert first.data == {"calls": 1}

    key = get_cache_key(request, key_prefix=prefix)
    assert key is not None
    assert caches["default"].get(key) is not None

    _, second = _call(probe, path)
    assert second.status_code == 200
    assert second.data == {"calls": 1}

    # Wait for the real Redis TTL (2s) to expire.
    deadline = time.monotonic() + 5
    while caches["default"].get(key) is not None:
        assert time.monotonic() < deadline, "the cached entry never expired"
        time.sleep(0.1)

    _, third = _call(probe, path)
    assert third.status_code == 200
    assert third.data == {"calls": 2}


def test_response_with_zero_max_age_is_not_cached():
    probe = _make_probe_view("ZeroMaxAgeProbeView", max_age=0)
    path = "/probe/zero-max-age/"
    prefix = response_cache_key_prefix("ZeroMaxAgeProbeView", "get")

    request, first = _call(probe, path)
    assert first.status_code == 200
    assert first.data == {"calls": 1}

    key = get_cache_key(request, key_prefix=prefix)
    assert key is None or caches["default"].get(key) is None

    _, second = _call(probe, path)
    assert second.status_code == 200
    assert second.data == {"calls": 2}
