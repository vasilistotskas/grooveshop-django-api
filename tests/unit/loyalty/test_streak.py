from datetime import date, timedelta

import pytest

from loyalty.models import ReadingStreak
from loyalty.reading import Terms, still_reading
from loyalty.streak import Run, advance


@pytest.mark.parametrize(
    ("gap", "grace", "grace_used", "completed", "expected"),
    [
        (None, 1, 0, False, False),
        # grace = 0: shows at gap 1, hides at gap 2
        (1, 0, 0, False, True),
        (2, 0, 0, False, False),
        (1, 0, 0, True, True),
        (2, 0, 0, True, False),
        # grace = 1: shows at gap 2, hides at gap 3; used grace drops max to 1
        (2, 1, 0, False, True),
        (3, 1, 0, False, False),
        (1, 1, 1, False, True),
        (2, 1, 1, False, False),
        (2, 1, 0, True, True),
        (3, 1, 0, True, False),
        # grace = 3: shows at gap 4, hides at gap 5; 1 used -> 3 vs 4
        (4, 3, 0, False, True),
        (5, 3, 0, False, False),
        (3, 3, 1, False, True),
        (4, 3, 1, False, False),
        (4, 3, 0, True, True),
        (5, 3, 0, True, False),
        # grace lowered below grace_used still allows yesterday (gap 1)
        (1, 1, 3, False, True),
        (2, 1, 3, False, False),
    ],
)
def test_still_reading(gap, grace, grace_used, completed, expected):
    today = date(2026, 3, 29)
    last = today - timedelta(days=gap) if gap is not None else None
    row = ReadingStreak(
        last_read=last,
        grace_used=grace_used,
        completed=completed,
        show_badge=True,
    )
    terms = Terms(points=10, target=7, grace=grace)
    assert still_reading(row, today, terms) is expected


@pytest.mark.parametrize(
    ("gap", "previous", "target", "grace", "expected"),
    [
        (None, Run(), 7, 1, Run(1)),
        (0, Run(3), 7, 1, Run(3)),
        (-1, Run(3), 7, 1, Run(3)),
        (1, Run(3), 7, 1, Run(4)),
        (2, Run(3), 7, 1, Run(4, 1)),
        (3, Run(3), 7, 1, Run(1)),
        (2, Run(3, 1), 7, 1, Run(1)),
        (2, Run(3), 7, 0, Run(1)),
        (1, Run(6), 7, 1, Run(7, 0, True)),
        (0, Run(7, 1, True), 7, 1, Run(7, 1, True)),
        (1, Run(7, 1, True), 9, 1, Run(1)),
        (1, Run(5), 4, 1, Run(6, 0, True)),
        (0, Run(5), 4, 1, Run(5)),
        (1, Run(2, 1), 7, 0, Run(3, 1)),
    ],
)
def test_advance(gap, previous, target, grace, expected):
    # The clocks go forward in Athens on this day.
    today = date(2026, 3, 29)
    last = today - timedelta(days=gap) if gap is not None else None
    assert (
        advance(last, today, previous, target=target, grace=grace) == expected
    )
