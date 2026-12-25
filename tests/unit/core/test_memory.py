"""The ceiling for the memory of one piece of work."""

from __future__ import annotations

import resource

import pytest

from core.memory import at_most_more

MB = 1 << 20


def limits() -> tuple[int, int]:
    return resource.getrlimit(resource.RLIMIT_AS)


def test_more_than_the_ceiling_is_an_error_and_not_a_killed_process():
    before = limits()

    with pytest.raises(MemoryError), at_most_more(50 * MB):
        bytearray(200 * MB)

    assert limits() == before
    assert len(bytearray(200 * MB)) == 200 * MB


def test_less_is_left_alone():
    with at_most_more(300 * MB):
        assert len(bytearray(100 * MB)) == 100 * MB


def test_a_lower_limit_that_is_there_already_stays():
    before = limits()

    with at_most_more(300 * MB):
        lower = limits()
        with at_most_more(600 * MB):
            assert limits() == lower
        assert limits() == lower

    assert limits() == before
