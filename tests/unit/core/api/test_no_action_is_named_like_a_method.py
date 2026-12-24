"""DRF takes a viewset's attribute named like an HTTP method as that method's
handler, on every route of the viewset that does not map the method: an action
``post`` answered every POST to a GET-only route with a 500 (#1297)."""

from __future__ import annotations

from django.urls import get_resolver
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSetMixin

from settings.database import PUBLIC_SCHEMA_URLCONF

# ``APIView`` answers OPTIONS for every view itself.
METHODS = [name for name in APIView.http_method_names if name != "options"]


def _subclasses(cls: type) -> set[type]:
    found = set(cls.__subclasses__())
    return found.union(*(_subclasses(sub) for sub in found))


def _viewsets() -> list[type]:
    # Loading both URLconfs imports every viewset that is served.
    for urlconf in (None, PUBLIC_SCHEMA_URLCONF):
        assert get_resolver(urlconf).url_patterns
    return sorted(_subclasses(ViewSetMixin), key=lambda cls: cls.__qualname__)


def test_no_viewset_has_an_attribute_named_like_an_http_method():
    viewsets = _viewsets()
    assert any(cls.__name__ == "BlogCommentViewSet" for cls in viewsets)

    named = [
        f"{cls.__module__}.{cls.__qualname__}.{method}"
        for cls in viewsets
        for method in METHODS
        if hasattr(cls, method)
    ]

    assert named == []
