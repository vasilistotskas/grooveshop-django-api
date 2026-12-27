"""How one value of a product is written in a cell and read back.

A cell is a text, a number or empty, whatever the file: what an XLSX and a
CSV do to it on top is ``product.catalogue.files``. Reading what was written
gives the same value, but for what no spreadsheet keeps: a line break comes
back as ``\\n`` and a control character is gone.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.utils import numbers
from core.utils.numbers import (
    NOT_A_NUMBER,
    THOUSANDS_OR_DECIMALS,
    THOUSANDS_OR_WHOLE,
    without_trailing_zeros,
)
from product.enum.unit import NetQuantityUnit

type Cell = str | int | float | Decimal | None
#: A cell as JSON keeps it.
type Stored = str | int | None

#: What XML 1.0 cannot hold, so no XLSX can: openpyxl refuses the control
#: characters and writes the last two into a file nothing opens.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

#: Between the values of a list, the levels of a path, an attribute and its
#: values, and two attributes. In a name each follows a backslash.
ITEM, LEVEL, NAME, GROUP = "|", ">", ":", ";"

#: The digits a spreadsheet keeps of a number: a longer code has lost its end.
_DIGITS = 15

#: A number as a person writes it. ``Decimal`` reads more: ``12_50`` as 1250.
_WRITTEN = re.compile(r"[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)", re.ASCII)
#: A number as a spreadsheet shortens it, its last digits gone.
_SHORTENED = re.compile(r"[+-]?\d(?:[.,]\d+)?E[+-]?\d+", re.IGNORECASE)

#: A measure is stored as a float of another unit: 7 cm is 0.07 m.
_MEASURE_PLACES = Decimal("0.000001")


class CellError(ValueError):
    """A cell that cannot be read as its column, and why, for the person
    who has to correct it."""

    def __init__(self, why: StrOrPromise) -> None:
        super().__init__(why)
        self.why = why


class FormulaWithoutResult:
    """A cell with a formula whose result the file does not hold: read as it
    is, it would pass for an empty cell."""


FORMULA_WITHOUT_RESULT = FormulaWithoutResult()

#: How Excel shows a cell it could not work out, in English and in Greek.
FAILURES = frozenset(
    {
        "#NULL!",
        "#DIV/0!",
        "#VALUE!",
        "#REF!",
        "#NAME?",
        "#NUM!",
        "#N/A",
        "#SPILL!",
        "#CALC!",
        "#ERROR!",
        "#ΚΕΝΟ!",
        "#ΔΙΑΙΡ/0!",
        "#ΤΙΜΗ!",
        "#ΑΝΑΦ!",
        "#ΟΝΟΜΑ?",
        "#ΑΡΙΘ!",
        "#Δ/Υ",
    }
)


def why_lost(cell: Any) -> StrOrPromise | None:
    """Why *cell* no longer holds what was written in it, if so: a formula
    without its result, a date the spreadsheet made of it, an error."""
    if cell is FORMULA_WITHOUT_RESULT:
        return _(
            "The cell has a formula without a saved result. Open the "
            "file in your spreadsheet and save it again."
        )
    if isinstance(cell, date | time | timedelta):
        return _(
            "The spreadsheet turned this into a date. Format the cell as "
            "text and write it again."
        )
    if isinstance(cell, str) and cell.strip().upper() in FAILURES:
        return _("The cell shows a spreadsheet error, not a value.")
    return None


TWO_MARKS = _("Write the number with one mark for its decimals, as 12,50.")
SHORTENED = _(
    "The spreadsheet shortened this number, so its last digits may be gone. "
    "Write it whole."
)
NOT_WHOLE = _("Write a whole number.")
NOT_A_FLAG = _("Write 1 for yes or 0 for no.")
NOT_ATTRIBUTES = _("Write each attribute as Colour: Red | Blue.")
NOT_A_UNIT = _(
    "Write g for grams, kg for kilograms, ml for millilitres, l for litres, "
    "m for metres, m2 for square metres, m3 for cubic metres, wash for "
    "washes, dose for doses or piece for pieces."
)
TOO_LARGE = _("This number is too large.")


@dataclass(frozen=True, slots=True)
class Ref:
    """A category, brand, attribute, value, tag or group by its number, where
    a name does not say which one: ``#12`` in a cell."""

    id: int

    def __str__(self) -> str:
        return f"#{self.id}"


#: How a file names a row of the store.
type Name = str | Ref

_NUMBERED = re.compile(r"#([0-9]{1,18})")
#: A name that would be read as a number, or as one that already says not.
_LIKE_NUMBERED = re.compile(r"\\*#[0-9]{1,18}")


def stored(cell: Cell) -> Stored:
    return str(cell) if isinstance(cell, Decimal | float) else cell


@dataclass(frozen=True, slots=True, eq=False)
class CellKind:
    """How a column's values are written and read. Each is itself alone: two
    that write and read alike are still two (``NUMBER`` and ``QUANTITY``)."""

    write: Callable[[Any], Cell]
    read: Callable[[Cell], Any]
    #: The XLSX number format; ``@`` keeps a code a text when it is edited.
    number_format: str = "General"


def plain(value: str) -> str:
    """*value* as every spreadsheet keeps it."""
    unbroken = value.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", unbroken)


def _write_text(value: str | None) -> Cell:
    return plain(value or "") or None


def _read_text(cell: Cell) -> str:
    if cell is None:
        return ""
    if isinstance(cell, str):
        return plain(cell)
    # A code typed into a cell without the text format is a number.
    number = _read_number(cell)
    return f"{number:f}" if number is not None else ""


def _read_unit(cell: Cell) -> str:
    unit = unicodedata.normalize("NFKC", _read_text(cell)).strip().lower()
    if unit and unit not in NetQuantityUnit:
        raise CellError(NOT_A_UNIT)
    return unit


def _write_number(value: Decimal | None) -> Cell:
    return None if value is None else without_trailing_zeros(value)


def _write_measure(value: Decimal | float | None) -> Cell:
    if value is None:
        return None
    return without_trailing_zeros(Decimal(str(value)).quantize(_MEASURE_PLACES))


def _read_number(cell: Cell) -> Decimal | None:
    if cell is None:
        return None
    text = str(cell).strip()
    if not text:
        return None
    if isinstance(cell, str) and not _WRITTEN.fullmatch(text):
        if "," in text and "." in text:
            raise CellError(TWO_MARKS)
        raise CellError(
            SHORTENED if _SHORTENED.fullmatch(text) else NOT_A_NUMBER
        )
    try:
        number = Decimal(text.replace(",", "."))
    except InvalidOperation as error:
        raise CellError(NOT_A_NUMBER) from error
    if not number.is_finite():
        raise CellError(NOT_A_NUMBER)
    if number.adjusted() >= _DIGITS:
        raise CellError(TOO_LARGE)
    if number.adjusted() < -_DIGITS:
        # What a spreadsheet's arithmetic leaves of a zero.
        return Decimal(0)
    return without_trailing_zeros(number)


def may_be_thousands(cell: Any) -> bool:
    """Whether the mark in *cell* can stand before decimals or thousands. In
    a number of the spreadsheet's own it cannot."""
    return isinstance(cell, str) and numbers.may_be_thousands(cell)


def read_as(number: Decimal) -> StrOrPromise:
    """How *number* was read where its mark could stand for thousands."""
    return _("This is read as %(read)s and not as %(other)s.") % {
        "read": number_format(number),
        "other": number_format(without_trailing_zeros(number * 1000)),
    }


def _read_money(cell: Cell) -> Decimal | None:
    # No price has three decimals, so this is as likely a thousand.
    if may_be_thousands(cell):
        raise CellError(THOUSANDS_OR_DECIMALS)
    return _read_number(cell)


def _read_whole(cell: Cell) -> int | None:
    if may_be_thousands(cell):
        raise CellError(THOUSANDS_OR_WHOLE)
    number = _read_number(cell)
    if number is None:
        return None
    if number != number.to_integral_value():
        raise CellError(NOT_WHOLE)
    return int(number)


def _read_flag(cell: Cell) -> bool | None:
    number = _read_whole(int(cell) if isinstance(cell, bool) else cell)
    if number not in (None, 0, 1):
        raise CellError(NOT_A_FLAG)
    return None if number is None else bool(number)


def tidy(name: str) -> str:
    """*name* as a list of names keeps it: one space for each run of them,
    and each accent in one way, as a Mac types some apart from their letter."""
    return unicodedata.normalize("NFC", " ".join(plain(name).split()))


def _escaped(name: Name, separators: str) -> str:
    if isinstance(name, Ref):
        return str(name)
    return re.sub(
        rf"[\\{re.escape(separators)}]",
        lambda match: f"\\{match.group()}",
        tidy(name),
    )


def _escaped_name(name: Name, separators: str) -> str:
    """``_escaped`` where a number stands for a row: a name that only looks
    like one follows a backslash."""
    written = _escaped(name, separators)
    if isinstance(name, str) and _NUMBERED.fullmatch(written):
        return f"\\{written}"
    return written


def _parts(text: str, separator: str) -> list[str]:
    """*text* cut at each *separator* that no backslash precedes, the
    backslashes kept."""
    parts, current, escaped = [], [], False
    for char in text:
        if escaped or char == "\\":
            escaped = not escaped
            current.append(char)
        elif char == separator:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    return [*parts, "".join(current)]


def _unescaped(part: str) -> str:
    return re.sub(r"\\(.)", r"\1", part.strip(), flags=re.DOTALL)


def _name(part: str) -> Name:
    number = _NUMBERED.fullmatch(part.strip())
    return Ref(int(number[1])) if number else _unescaped(part)


def _list_kind(
    separator: str,
    joint: str,
    write_one: Callable[[Any, str], str],
    read_one: Callable[[str], Any],
) -> CellKind:
    def write(values: Sequence[Any]) -> Cell:
        if not any(values):
            return None
        return joint.join(write_one(value, separator) for value in values)

    def read(cell: Cell) -> list[Any]:
        text = _read_text(cell)
        if not text.strip():
            return []
        return [read_one(part) for part in _parts(text, separator)]

    return CellKind(write, read)


def _write_name(name: Name | None) -> Cell:
    if name is None or isinstance(name, Ref):
        return None if name is None else str(name)
    written = plain(name)
    if _LIKE_NUMBERED.fullmatch(written):
        return f"\\{written}"
    return written or None


def _read_name(cell: Cell) -> Name:
    text = _read_text(cell).strip()
    if number := _NUMBERED.fullmatch(text):
        return Ref(int(number[1]))
    return text[1:] if _LIKE_NUMBERED.fullmatch(text) else text


_IN_ATTRIBUTES = f"{ITEM}{NAME}{GROUP}"


def _write_attributes(groups: Sequence[tuple[Name, Sequence[Name]]]) -> Cell:
    return (
        f"{GROUP} ".join(
            f"{_escaped_name(name, _IN_ATTRIBUTES)}{NAME} "
            + f" {ITEM} ".join(
                _escaped_name(value, _IN_ATTRIBUTES) for value in values
            )
            for name, values in groups
        )
        or None
    )


def _read_attributes(cell: Cell) -> list[tuple[Name, list[Name]]]:
    """Each attribute with its values; ``Colour:`` has none."""
    groups = []
    for group in _parts(_read_text(cell), GROUP):
        if not group.strip():
            continue
        name, *values = _parts(group, NAME)
        if len(values) != 1 or not name.strip():
            raise CellError(NOT_ATTRIBUTES)
        groups.append(
            (
                _name(name),
                [
                    _name(value)
                    for value in _parts(values[0], ITEM)
                    if value.strip()
                ],
            )
        )
    return groups


TEXT = CellKind(_write_text, _read_text)
CODE = CellKind(_write_text, _read_text, "@")
#: The unit of a quantity, however it is typed: ``KG``, ``m²``.
UNIT = CellKind(_write_text, _read_unit)
MONEY = CellKind(_write_number, _read_money, "0.00")
NUMBER = CellKind(_write_number, _read_number)
#: A number whose three decimals can be meant as thousands, so that an unclear
#: one is refused. It writes and reads as ``NUMBER`` does.
QUANTITY = CellKind(_write_number, _read_number)
MEASURE = CellKind(_write_measure, _read_number)
WHOLE = CellKind(lambda value: value, _read_whole)
#: 1 or 0: a spreadsheet writes TRUE in its own language.
FLAG = CellKind(int, _read_flag)
#: One name, whole: nothing in it separates.
NAME_OR_NUMBER = CellKind(_write_name, _read_name)
#: Texts and addresses.
ITEMS = _list_kind(ITEM, f" {ITEM} ", _escaped, _unescaped)
NAMES = _list_kind(ITEM, f" {ITEM} ", _escaped_name, _name)
PATH = _list_kind(LEVEL, f" {LEVEL} ", _escaped_name, _name)
ATTRIBUTES = CellKind(_write_attributes, _read_attributes)
