# Types for django-money's model field, which ships none.
#
# At run time `MoneyField` is a `DecimalField` whose descriptor
# (`MoneyFieldProxy`) reads a `Money` built from the amount and its currency
# column, and takes a `Money` or a plain amount (`validate_money_value`,
# `prepare_value`). Without these types django-stubs reads it as a plain
# `DecimalField`, getting `Decimal` and refusing `Money`. The rest of
# djmoney is read from its own source: this package is partial (PEP 561).
# The overloads follow django-stubs' guide to typing a custom field.
import decimal
from collections.abc import Callable, Iterable
from typing import Any, Literal, overload

from django.db import models
from django.db.models.expressions import Expression
from django.db.models.fields import NOT_PROVIDED, FieldInitKwargs
from django.utils.functional import _StrOrPromise
from djmoney.money import Money
from typing_extensions import TypeVar, Unpack

_ST_contra = TypeVar(
    "_ST_contra",
    contravariant=True,
    default=Money | decimal.Decimal | float | str,
)
_GT_co = TypeVar("_GT_co", covariant=True, default=Money)

class CurrencyField(models.CharField):
    price_field: MoneyField | None

class MoneyField(models.DecimalField[_ST_contra, _GT_co]):
    default_currency: str | Callable[[], str] | None
    currency_choices: Iterable[tuple[str, str]]
    currency_max_length: int
    currency_field_name: str | None
    # `MoneyField()` or `MoneyField(null=False)`: keeps the type var defaults.
    @overload
    def __init__(
        self,
        verbose_name: _StrOrPromise | None = None,
        name: str | None = None,
        max_digits: int | None = None,
        decimal_places: int = ...,
        default_currency: str | Callable[[], str] | None = ...,
        currency_choices: Iterable[tuple[str, str]] = ...,
        currency_max_length: int = ...,
        currency_field_name: str | None = None,
        money_descriptor_class: type = ...,
        *,
        null: Literal[False] = False,
        primary_key: bool = False,
        db_default: type[NOT_PROVIDED] | Expression | Any = ...,
        **kwargs: Unpack[FieldInitKwargs],
    ) -> None: ...
    # `MoneyField(null=True)`: the `self` annotation gives the nullable type.
    @overload
    def __init__(
        self: MoneyField[
            Money | decimal.Decimal | float | str | None, Money | None
        ],
        verbose_name: _StrOrPromise | None = None,
        name: str | None = None,
        max_digits: int | None = None,
        decimal_places: int = ...,
        default_currency: str | Callable[[], str] | None = ...,
        currency_choices: Iterable[tuple[str, str]] = ...,
        currency_max_length: int = ...,
        currency_field_name: str | None = None,
        money_descriptor_class: type = ...,
        *,
        null: Literal[True],
        primary_key: bool = False,
        db_default: type[NOT_PROVIDED] | Expression | Any = ...,
        **kwargs: Unpack[FieldInitKwargs],
    ) -> None: ...
