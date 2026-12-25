"""How one value of a product is written in a cell and read back.

A cell is a text, a number or empty, whatever the file: what an XLSX and a
CSV do to it on top is ``product.catalogue.files``. Reading what was written
gives the same value, but for what no spreadsheet keeps: a line break comes
back as ``\\n`` and a control character is gone.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

type Cell = str | int | float | Decimal | None

#: What XML 1.0 cannot hold, so no XLSX can: openpyxl refuses the control
#: characters and writes the last two into a file nothing opens.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

#: Between the values of a list, the levels of a path, an attribute and its
#: values, and two attributes. In a name each follows a backslash.
ITEM, LEVEL, NAME, GROUP = "|", ">", ":", ";"

#: A measure is stored as a float of another unit: 7 cm is 0.07 m.
_MEASURE_PLACES = Decimal("0.000001")


class CellError(ValueError):
    """A cell that cannot be read as its column."""


@dataclass(frozen=True, slots=True)
class CellKind:
    """How a column's values are written and read."""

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


def _tidy(value: Decimal) -> Decimal:
    """*value* without trailing zeros, never in exponent form."""
    return Decimal(f"{value.normalize():f}")


def _write_number(value: Decimal | None) -> Cell:
    return None if value is None else _tidy(value)


def _write_measure(value: float | None) -> Cell:
    if value is None:
        return None
    return _tidy(Decimal(repr(value)).quantize(_MEASURE_PLACES))


def _read_number(cell: Cell) -> Decimal | None:
    if cell is None:
        return None
    text = str(cell).strip()
    if not text:
        return None
    if "," in text and "." in text:
        raise CellError(text)
    try:
        number = Decimal(text.replace(",", "."))
    except InvalidOperation as error:
        raise CellError(text) from error
    if not number.is_finite():
        raise CellError(text)
    return _tidy(number)


def _read_whole(cell: Cell) -> int | None:
    number = _read_number(cell)
    if number is None:
        return None
    if number != number.to_integral_value():
        raise CellError(str(cell))
    return int(number)


def _read_flag(cell: Cell) -> bool | None:
    number = _read_whole(int(cell) if isinstance(cell, bool) else cell)
    if number not in (None, 0, 1):
        raise CellError(str(cell))
    return None if number is None else bool(number)


def _write_reference(value: int | None) -> Cell:
    return None if value is None else f"#{value}"


def _read_reference(cell: Cell) -> int | None:
    text = _read_text(cell).strip()
    if not text:
        return None
    number = text.removeprefix("#")
    if not (number.isascii() and number.isdigit()):
        raise CellError(text)
    return int(number)


def _escaped(name: str, separators: str) -> str:
    return re.sub(
        rf"[\\{re.escape(separators)}]",
        lambda match: f"\\{match.group()}",
        " ".join(plain(name).split()),
    )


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


def _list_kind(separator: str, joint: str) -> CellKind:
    def write(values: Sequence[str]) -> Cell:
        if not any(values):
            return None
        return joint.join(_escaped(value, separator) for value in values)

    def read(cell: Cell) -> list[str]:
        text = _read_text(cell)
        if not text.strip():
            return []
        return [_unescaped(part) for part in _parts(text, separator)]

    return CellKind(write, read)


_IN_ATTRIBUTES = f"{ITEM}{NAME}{GROUP}"


def _write_attributes(groups: Sequence[tuple[str, Sequence[str]]]) -> Cell:
    return (
        f"{GROUP} ".join(
            f"{_escaped(name, _IN_ATTRIBUTES)}{NAME} "
            + f" {ITEM} ".join(
                _escaped(value, _IN_ATTRIBUTES) for value in values
            )
            for name, values in groups
        )
        or None
    )


def _read_attributes(cell: Cell) -> list[tuple[str, list[str]]]:
    groups = []
    for group in _parts(_read_text(cell), GROUP):
        if not group.strip():
            continue
        name, *values = _parts(group, NAME)
        if len(values) != 1:
            raise CellError(group.strip())
        groups.append(
            (
                _unescaped(name),
                [_unescaped(value) for value in _parts(values[0], ITEM)],
            )
        )
    return groups


TEXT = CellKind(_write_text, _read_text)
CODE = CellKind(_write_text, _read_text, "@")
MONEY = CellKind(_write_number, _read_number, "0.00")
NUMBER = CellKind(_write_number, _read_number)
MEASURE = CellKind(_write_measure, _read_number)
WHOLE = CellKind(lambda value: value, _read_whole)
#: 1 or 0: a spreadsheet writes TRUE in its own language.
FLAG = CellKind(int, _read_flag)
REFERENCE = CellKind(_write_reference, _read_reference)
ITEMS = _list_kind(ITEM, f" {ITEM} ")
PATH = _list_kind(LEVEL, f" {LEVEL} ")
ATTRIBUTES = CellKind(_write_attributes, _read_attributes)
