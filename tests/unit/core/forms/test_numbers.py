from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from djmoney.money import Money

from core.forms.numbers import (
    TypedDecimalField,
    TypedFloatField,
    TypedMoneyField,
)
from core.utils.numbers import THOUSANDS_OR_DECIMALS


@pytest.mark.parametrize("typed", ["1234,50", "1234.50", "1.234,50"])
def test_a_price_is_read_with_either_mark(typed):
    field = TypedMoneyField(max_digits=11, decimal_places=2)
    assert field.clean([typed, "EUR"]) == Money(Decimal("1234.50"), "EUR")


def test_a_price_that_is_two_numbers_is_refused_in_plain_words():
    field = TypedMoneyField(max_digits=11, decimal_places=2)
    with pytest.raises(ValidationError) as refused:
        field.clean(["1.234", "EUR"])
    assert refused.value.messages == [str(THOUSANDS_OR_DECIMALS)]


@pytest.mark.parametrize("typed", ["1234,50", "24,905", "0,50"])
def test_a_price_keeps_its_own_limits(typed):
    field = TypedMoneyField(max_digits=5, decimal_places=2, min_value=1)
    with pytest.raises(ValidationError):
        field.clean([typed, "EUR"])


def test_an_empty_price_stays_empty():
    field = TypedMoneyField(max_digits=11, decimal_places=2, required=False)
    assert field.clean(["", "EUR"]) is None


@pytest.mark.parametrize(
    ("typed", "changed"),
    [("24,90", False), ("24.90", False), ("24,91", True), ("1.234", True)],
)
def test_the_same_price_with_a_comma_is_no_change(typed, changed):
    field = TypedMoneyField(max_digits=11, decimal_places=2)
    shown = Money(Decimal("24.90"), "EUR")
    assert field.has_changed(shown, [typed, "EUR"]) is changed


def test_three_decimals_make_a_field_fine():
    fine = TypedDecimalField(decimal_places=3)
    assert fine.clean("1.234") == Decimal("1.234")
    with pytest.raises(ValidationError):
        TypedDecimalField(decimal_places=2).clean("1.234")


def test_a_weight_is_read_with_a_comma():
    assert TypedFloatField().clean("0,075") == 0.075


@pytest.mark.parametrize("field", [TypedDecimalField(), TypedFloatField()])
def test_the_box_is_a_text_box(field):
    """A browser empties a number box it cannot read by its own language."""
    assert field.widget.input_type == "text"
    assert field.widget.attrs["inputmode"] == "decimal"
