"""Raw JSON bodies for the tests of how deep a body may nest."""

from __future__ import annotations


def nested_objects(levels: int) -> str:
    """Objects nested *levels* deep, around a number."""
    return '{"a":' * levels + "1" + "}" * levels
