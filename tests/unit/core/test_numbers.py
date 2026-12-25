"""The table of ``core.utils.numbers``, row by row."""

from decimal import Decimal

import pytest

from core.utils.numbers import (
    NOT_A_NUMBER,
    THOUSANDS_OR_DECIMALS,
    NumberError,
    read_number,
)

READ = {
    "24,90": "24.90",
    "24.90": "24.90",
    "24": "24",
    " 24,90 ": "24.90",
    "1234,5": "1234.5",
    ",50": "0.50",
    ".50": "0.50",
    "0,125": "0.125",
    "0.125": "0.125",
    "1234.567": "1234.567",
    "1.234,50": "1234.50",
    "1,234.50": "1234.50",
    "1.234,567": "1234.567",
    "1.234.567": "1234567",
    "1,234,567": "1234567",
    "1.234.567,89": "1234567.89",
    "-5,50": "-5.50",
    "-1.234,50": "-1234.50",
}
AMBIGUOUS = ["1.234", "1,234", "12.500", "999,000", "-1.234", " 1.234 "]
NOT_NUMBERS = [
    "24,",
    "24.",
    "1.23.45",
    "12,34,50",
    "1.234,50,00",
    "1.234.50",
    "1.2345,60",
    "0.123.456",
    "1 234,50",
    "1\u00a0234,50",
    "24,90 €",
    "12_50",
    "1e3",
    "NaN",
    "Infinity",
    "٢٤",
    "--5",
    "abc",
    ",",
]


@pytest.mark.parametrize(("typed", "value"), READ.items())
@pytest.mark.parametrize("fine", [False, True])
def test_a_clear_number_is_read(typed, value, fine):
    assert read_number(typed, fine=fine) == Decimal(value)


@pytest.mark.parametrize("typed", AMBIGUOUS)
def test_a_price_that_is_two_numbers_is_refused(typed):
    with pytest.raises(NumberError) as refused:
        read_number(typed)
    assert refused.value.why == THOUSANDS_OR_DECIMALS


@pytest.mark.parametrize("typed", NOT_NUMBERS)
def test_what_nobody_writes_as_a_number_is_refused(typed):
    with pytest.raises(NumberError) as refused:
        read_number(typed)
    assert refused.value.why == NOT_A_NUMBER


@pytest.mark.parametrize(
    ("typed", "value"),
    [
        ("1.234", "1.234"),
        ("1,234", "1.234"),
        ("0E-7", "0"),
        ("1e-05", "0.00001"),
    ],
)
def test_a_fine_field_reads_back_what_it_shows(typed, value):
    assert read_number(typed, fine=True) == Decimal(value)
