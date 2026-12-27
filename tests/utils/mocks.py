"""What a test put a mock in place of, read as the mock it is."""

from __future__ import annotations

from unittest.mock import Mock


def mocked(replaced: object) -> Mock:
    """*replaced*, whose declared type is the real one's: fails when nothing
    replaced it."""
    assert isinstance(replaced, Mock), type(replaced)
    return replaced
