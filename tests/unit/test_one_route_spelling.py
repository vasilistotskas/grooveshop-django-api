"""One spelling per route: no DRF format-suffix twin (``.json``, ``.api``).

``format_suffix_patterns`` gave every route a second spelling the ingress,
the storefront and the gateway never name. The whole URL tree of both
urlconfs, the store hosts' and the platform host's, is walked, so a module
that wraps its patterns again fails here whichever app it is in.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from django.conf import settings
from django.urls import URLPattern, URLResolver, get_resolver

# The platform host's urlconf, read where it is defined: tests/conftest.py
# removes it from django.conf.settings so the tests route through ROOT_URLCONF.
from settings.database import PUBLIC_SCHEMA_URLCONF

#: What the wrapper leaves in a pattern: the ``path()`` converter it
#: registers (``drf_format_suffix``, with the allowed suffixes appended) and
#: the named group of its ``re_path()`` form.
SUFFIX_MARKS = ("drf_format_suffix", "(?P<format>")


def _patterns(
    entries: list[URLPattern | URLResolver], prefix: str = ""
) -> Iterator[str]:
    for entry in entries:
        route = prefix + str(entry.pattern)
        if isinstance(entry, URLResolver):
            yield from _patterns(entry.url_patterns, route)
        else:
            yield route


@pytest.mark.parametrize(
    "urlconf", [settings.ROOT_URLCONF, PUBLIC_SCHEMA_URLCONF]
)
def test_no_route_has_a_format_suffix_spelling(urlconf):
    routes = list(_patterns(get_resolver(urlconf).url_patterns))

    assert any("api/v1/" in route for route in routes)
    assert [
        route for route in routes if any(m in route for m in SUFFIX_MARKS)
    ] == []
