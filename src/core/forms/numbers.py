"""Number fields that read what a person types.

``24,90`` and ``24.90`` are both twenty-four ninety, and a text that is two
numbers to two people is refused: the rule and its table are
``core.utils.numbers``. ``admin.base.NUMBER_OVERRIDES`` gives these fields to
every whole, decimal and money column of the admin; a form that declares its
own decimal field uses :class:`TypedDecimalField`.

One text is never refused as unclear: the one the box itself showed. A weight
of 1.234 g is shown as ``1.234``, and saving the page untouched keeps it.

The decimals' boxes are text boxes. A browser empties a number box whose text
it cannot read by its own language, and the server then sees no value at all.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from djmoney.forms.fields import MoneyField
from unfold.widgets import UnfoldAdminTextInputWidget

from core.utils.numbers import (
    THOUSANDS_OR_WHOLE,
    NumberError,
    may_be_thousands,
    read_number,
    two_readings,
    without_trailing_zeros,
)

#: A phone's number keyboard has no minus on an iPhone: a field that takes a
#: negative number passes ``attrs={"inputmode": "text"}``.
DECIMAL_KEYBOARD = {"inputmode": "decimal"}


class NumberBox(UnfoldAdminTextInputWidget):
    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        super().__init__(attrs={**DECIMAL_KEYBOARD, **(attrs or {})})


def _refuse(why: Any) -> ValidationError:
    return ValidationError(why, code="invalid")


class ShownNumber(forms.Field):
    """A number field that knows the text its box showed."""

    #: Set on the form's own copy of the field.
    shown: str | None = None

    def remember(self, initial: Any) -> None:
        """Keep the text the box shows for *initial*."""
        self.shown = self.widget.format_value(self.prepare_value(initial))

    def get_bound_field(self, form: forms.BaseForm, field_name: str) -> Any:
        # A form asks for the bound field before it reads any data.
        bound = super().get_bound_field(form, field_name)
        self.remember(bound.initial)
        return bound

    def is_typed(self, value: Any) -> bool:
        """Whether *value* is a text a person wrote."""
        return (
            isinstance(value, str)
            and bool(value.strip())
            and value.strip() != self.shown
        )


class TypedDecimalField(ShownNumber, forms.DecimalField):
    widget = NumberBox

    def prepare_value(self, value: Any) -> Any:
        # 750.000, as a column of three decimals has it, is 750 thousand to
        # half the people who see it.
        if isinstance(value, Decimal) and self.decimal_places != 2:
            value = without_trailing_zeros(value)
        return super().prepare_value(value)

    def to_python(self, value: Any) -> Any:
        if self.is_typed(value):
            value = self._read(value)
        return super().to_python(value)

    def _read(self, text: str) -> Any:
        if may_be_thousands(text) and self.decimal_places != 2:
            raise _refuse(two_readings(text))
        try:
            # ``two_readings`` asks for 1,4880 where 1.488 is meant.
            return without_trailing_zeros(read_number(text))
        except NumberError as error:
            raise _refuse(error.why) from error


class TypedFloatField(ShownNumber, forms.FloatField):
    widget = NumberBox

    def to_python(self, value: Any) -> Any:
        if self.is_typed(value):
            if may_be_thousands(value):
                raise _refuse(two_readings(value))
            try:
                value = read_number(value)
            except NumberError as error:
                raise _refuse(error.why) from error
        return super().to_python(value)


class TypedIntegerField(forms.IntegerField):
    """Django reads ``1.000`` as 1: it drops the decimals that are zero."""

    def to_python(self, value: Any) -> Any:
        if isinstance(value, str) and may_be_thousands(value):
            raise _refuse(THOUSANDS_OR_WHOLE)
        return super().to_python(value)


class TypedMoneyField(MoneyField):
    """django-money's amount and currency; it builds its amount field itself,
    so the amount is read before that field sees it."""

    @staticmethod
    def _read_amount(value: Any) -> Any:
        if not isinstance(value, list | tuple) or not value:
            return value
        amount, *rest = value
        if isinstance(amount, str) and amount.strip():
            try:
                amount = read_number(amount)
            except NumberError as error:
                raise _refuse(error.why) from error
        return [amount, *rest]

    def clean(self, value: Any) -> Any:
        return super().clean(self._read_amount(value))

    def has_changed(self, initial: Any, data: Any) -> bool:
        try:
            data = self._read_amount(data)
        except ValidationError:
            return True
        return super().has_changed(initial, data)
