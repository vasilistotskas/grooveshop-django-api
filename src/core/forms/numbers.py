"""Decimal, float and money fields that read what a person types.

``24,90`` and ``24.90`` are both twenty-four ninety, and a text that is two
numbers to two people is refused: the rule and its table are
``core.utils.numbers``. ``admin.base.NUMBER_OVERRIDES`` gives these fields to
every decimal and money column of the admin; a form that declares its own
decimal field uses :class:`TypedDecimalField`.

The boxes are text boxes. A browser empties a number box whose text it cannot
read by its own language, and the server then sees no value at all.
"""

from __future__ import annotations

from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from djmoney.forms.fields import MoneyField
from unfold.widgets import UnfoldAdminTextInputWidget

from core.utils.numbers import NumberError, read_number

#: A phone's number keyboard has no minus on an iPhone: a field that takes a
#: negative number passes ``attrs={"inputmode": "text"}``.
DECIMAL_KEYBOARD = {"inputmode": "decimal"}

#: From three decimals on, 1.234 is a value the field itself can show.
_FINE_PLACES = 3


class NumberInput(UnfoldAdminTextInputWidget):
    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        super().__init__(attrs={**DECIMAL_KEYBOARD, **(attrs or {})})


def _read(value: Any, *, fine: bool) -> Any:
    if not isinstance(value, str) or not value.strip():
        return value
    try:
        return read_number(value, fine=fine)
    except NumberError as error:
        raise ValidationError(error.why, code="invalid") from error


class TypedDecimalField(forms.DecimalField):
    widget = NumberInput

    def to_python(self, value: Any) -> Any:
        places = self.decimal_places
        fine = places is None or places >= _FINE_PLACES
        return super().to_python(_read(value, fine=fine))


class TypedFloatField(forms.FloatField):
    widget = NumberInput

    def to_python(self, value: Any) -> Any:
        return super().to_python(_read(value, fine=True))


class TypedMoneyField(MoneyField):
    """django-money's amount and currency; it builds its amount field itself,
    so the amount is read before that field sees it."""

    @staticmethod
    def _read_amount(value: Any) -> Any:
        if not isinstance(value, list | tuple) or not value:
            return value
        return [_read(value[0], fine=False), *value[1:]]

    def clean(self, value: Any) -> Any:
        return super().clean(self._read_amount(value))

    def has_changed(self, initial: Any, data: Any) -> bool:
        try:
            data = self._read_amount(data)
        except ValidationError:
            return True
        return super().has_changed(initial, data)
