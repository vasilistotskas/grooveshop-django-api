import pytest

from cart.setting_validators import validate_reminder_hours_setting


@pytest.mark.parametrize(
    "value",
    [[], [1], [1, 24, 72], [168], [1, 2, 3, 4, 5]],
)
def test_accepts_increasing_whole_hours(value):
    assert validate_reminder_hours_setting(value) is True


@pytest.mark.parametrize(
    "value",
    [
        None,
        24,
        "24",
        (1, 2),
        [0],
        [169],
        [-1],
        [1.5],
        [24.0],
        ["24"],
        [True],
        [1, True],
        [24, 1],
        [24, 24],
        [1, 2, 3, 4, 5, 6],
    ],
)
def test_refuses_anything_else(value):
    assert validate_reminder_hours_setting(value) is False
