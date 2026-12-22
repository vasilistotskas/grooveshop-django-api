"""One time limit for a step that makes several provider calls."""

from __future__ import annotations

import time


class CallBudget:
    """What is left of *seconds*, counted from now, for the calls of one
    step made while a shopper waits. Each call asks for its own timeout, so
    the calls together end by the limit, however many there are."""

    def __init__(self, seconds: float) -> None:
        self._ends = time.monotonic() + seconds

    def timeout(self, at_most: float) -> tuple[float, float] | None:
        """The connect and read timeouts of the next call: half each of
        what is left, or of *at_most* when that is less, so the two
        together stay inside it. ``None`` once nothing is left: the call is
        not made.

        A read timeout bounds the wait for the next byte, so a provider
        that sends its answer byte by byte is not covered.
        """
        left = min(self._ends - time.monotonic(), at_most)
        return (left / 2, left / 2) if left > 0 else None
