"""Reading days in the store's calendar."""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Run:
    days: int = 0
    grace_used: int = 0
    completed: bool = False


def advance(
    last: date | None, today: date, run: Run, *, target: int, grace: int
) -> Run:
    """Only a new reading day can finish a run, even after a target change.

    Keep completion as a fact so raising the target cannot reopen a paid run.
    A cut to the grace allowance affects future misses only.
    """
    if last is not None and today <= last:
        return run
    missed = (today - last).days - 1 if last else 0
    if run.completed or (missed and run.grace_used + missed > grace):
        run = Run()
        missed = 0
    days = run.days + 1
    return Run(days, run.grace_used + missed, days >= target)
