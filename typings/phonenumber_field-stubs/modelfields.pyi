# Types for django-phonenumber-field's model field, which ships none.
#
# At run time `PhoneNumberField` is a `CharField` whose descriptor keeps what
# `phonenumber.to_python` makes of the value assigned: a `PhoneNumber` for any
# text, "" or `None` left as they are. Without these types django-stubs reads
# it as a plain `CharField`, getting `str`. The rest of phonenumber_field is
# read from its own source: this package is partial (PEP 561).
# The overloads follow django-stubs' guide to typing a custom field.
from typing import Any, Literal, TypeVar, Unpack, overload

import phonenumbers
from django.db import models
from django.db.models.expressions import Expression
from django.db.models.fields import NOT_PROVIDED, FieldInitKwargs
from django.utils.functional import _StrOrPromise
from phonenumber_field.phonenumber import PhoneNumber

_ST_contra = TypeVar(
    "_ST_contra",
    contravariant=True,
    default=PhoneNumber | phonenumbers.PhoneNumber | str,
)
_GT_co = TypeVar("_GT_co", covariant=True, default=PhoneNumber | Literal[""])

class PhoneNumberField(models.CharField[_ST_contra, _GT_co]):
    @property
    def region(self) -> str | None: ...
    # `PhoneNumberField()` or `null=False`: keeps the type var defaults.
    @overload
    def __init__(
        self,
        verbose_name: _StrOrPromise | None = None,
        name: str | None = None,
        *,
        region: str | None = None,
        max_length: int = ...,
        null: Literal[False] = False,
        primary_key: bool = False,
        db_default: type[NOT_PROVIDED] | Expression | Any = ...,
        **kwargs: Unpack[FieldInitKwargs],
    ) -> None: ...
    # `PhoneNumberField(null=True)`: the `self` annotation gives the
    # nullable type.
    @overload
    def __init__(
        self: PhoneNumberField[
            PhoneNumber | phonenumbers.PhoneNumber | str | None,
            PhoneNumber | Literal[""] | None,
        ],
        verbose_name: _StrOrPromise | None = None,
        name: str | None = None,
        *,
        region: str | None = None,
        max_length: int = ...,
        null: Literal[True],
        primary_key: bool = False,
        db_default: type[NOT_PROVIDED] | Expression | Any = ...,
        **kwargs: Unpack[FieldInitKwargs],
    ) -> None: ...
