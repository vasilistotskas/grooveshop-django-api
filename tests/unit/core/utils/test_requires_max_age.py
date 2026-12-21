"""``requires_max_age``: a method cached with ``cache_methods(None, ...)``
keeps each entry for the ``max-age`` its response states, so a response
without one is refused instead of being cached for
``CACHE_MIDDLEWARE_SECONDS``."""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.utils.cache import get_max_age

from core.utils.views import requires_max_age


def test_a_response_without_a_max_age_is_refused():
    def view(_request):
        return HttpResponse()

    with pytest.raises(ImproperlyConfigured, match="set Cache-Control max-age"):
        requires_max_age(view)(None)


def test_a_response_with_a_max_age_passes():
    def view(_request):
        response = HttpResponse()
        response["Cache-Control"] = "max-age=30"
        return response

    assert get_max_age(requires_max_age(view)(None)) == 30
