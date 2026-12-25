"""The URLs the project mounts, read from the URLconf itself."""

from __future__ import annotations

from collections.abc import Callable, Iterator

from django.urls import URLPattern, URLResolver


def routes(patterns, prefix: str = "") -> Iterator[tuple[str, Callable]]:
    """Every route under *patterns* and its view, in the order Django tries
    them: a route mounted twice comes twice, and the first one answers."""
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from routes(
                pattern.url_patterns, prefix + str(pattern.pattern)
            )
        elif isinstance(pattern, URLPattern):
            yield prefix + str(pattern.pattern), pattern.callback
