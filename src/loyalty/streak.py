"""Reading days in the store's calendar."""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Run:
    days: int = 0
    grace_used: int = 0
    completed: bool = False


def current(last: date | None, today: date, run: Run, *, grace: int) -> Run:
    """What remains before today's read, also used by comments and summaries."""
    if last is None:
        return Run()
    if today <= last:
        return run
    missed = (today - last).days - 1
    if run.completed or missed > max(0, grace - run.grace_used):
        return Run()
    return run


def advance(
    last: date | None, today: date, run: Run, *, target: int, grace: int
) -> Run:
    """Only a new reading day can finish a run, even after a target change.

    Keep completion as a fact so raising the target cannot reopen a paid run.
    A cut to the grace allowance affects future misses only.
    """
    if last is not None and today <= last:
        return run
    run = current(last, today, run, grace=grace)
    missed = (today - last).days - 1 if last and run.days else 0
    days = run.days + 1
    return Run(days, run.grace_used + missed, days >= target)
