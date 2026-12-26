from decimal import Decimal

import pytest
from django import forms
from django.core.exceptions import ValidationError
from djmoney.money import Money

from core.forms.numbers import (
    TypedDecimalField,
    TypedFloatField,
    TypedIntegerField,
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


def _form(field, initial, typed):
    form = type("Form", (forms.Form,), {"value": field})
    return form({"value": typed}, initial={"value": initial})


#: One field per kind of number column the admin has.
KINDS = {
    "a price": TypedDecimalField(max_digits=11, decimal_places=2),
    "a VAT rate": TypedDecimalField(max_digits=11, decimal_places=1),
    "three decimals": TypedDecimalField(max_digits=11, decimal_places=3),
    "a coordinate": TypedDecimalField(max_digits=11, decimal_places=7),
    "a store setting": TypedDecimalField(max_digits=20, decimal_places=10),
    "a float": TypedFloatField(),
    "a whole number": TypedIntegerField(),
}


@pytest.mark.parametrize("typed", ["1.000", "1.500"])
@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_of_column_asks_about_an_unclear_number(kind, typed):
    form = _form(KINDS[kind], 500, typed)

    assert not form.is_valid()
    assert form.errors.as_data()["value"][0].code == "invalid"


@pytest.mark.parametrize(
    ("kind", "stored"),
    [
        ("three decimals", Decimal("1.234")),
        ("a coordinate", Decimal("0E-7")),
        ("a coordinate", Decimal("40.5651290")),
        ("a store setting", Decimal("500.0000000000")),
        ("a float", 1.234),
        ("a float", 1e-05),
    ],
)
def test_what_the_box_shows_is_saved_untouched(kind, stored):
    widget = KINDS[kind].widget
    shown = widget.format_value(KINDS[kind].prepare_value(stored))
    form = _form(KINDS[kind], stored, shown)

    assert form.is_valid(), form.errors
    assert form.cleaned_data["value"] == stored
    assert not form.has_changed()


@pytest.mark.parametrize(
    ("stored", "shown"),
    [("750.000", "750"), ("1.500", "1.5"), ("1.488", "1.488")],
)
def test_a_box_shows_no_zeros_that_read_as_thousands(stored, shown):
    field = KINDS["three decimals"]
    assert str(field.prepare_value(Decimal(stored))) == shown


def test_the_way_out_that_a_refusal_names_is_taken():
    """1.488 can be 1488, and 1.4880 has a decimal too many but for its
    zero."""
    field = KINDS["three decimals"]
    with pytest.raises(ValidationError, match="1,4880"):
        field.clean("1.488")
    assert field.clean("1,4880") == Decimal("1.488")
    with pytest.raises(ValidationError):
        field.clean("1,4881")


def test_another_unclear_number_than_the_shown_one_is_refused():
    assert not _form(KINDS["a float"], 1.234, "1,234").is_valid()
    assert not _form(KINDS["a float"], 1.234, "1.235").is_valid()


def test_a_float_is_read_with_a_comma():
    assert TypedFloatField().clean("0,075") == 0.075


@pytest.mark.parametrize("field", [TypedDecimalField(), TypedFloatField()])
def test_the_box_is_a_text_box(field):
    """A browser empties a number box it cannot read by its own language."""
    assert field.widget.input_type == "text"
    assert field.widget.attrs["inputmode"] == "decimal"
