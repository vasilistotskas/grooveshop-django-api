from datetime import date, timedelta

import pytest

from loyalty.streak import Run, advance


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
