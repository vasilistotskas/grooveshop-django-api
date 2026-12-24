"""An uploaded catalogue file as rows of cells.

What a spreadsheet does to a file on the way is undone or named here: its
separator and encoding, the blank rows it adds, a formula it never worked out.
What a cell means is ``product.catalogue.checking``.
"""

from __future__ import annotations

import csv
import io
import zipfile
import zlib
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from openpyxl import load_workbook

from product.catalogue.columns import COLUMNS, CONTRACT_VERSION
from product.catalogue.files import (
    META_SHEET,
    PRODUCTS_SHEET,
    VERSION,
    read_csv_text,
    read_xlsx_text,
)
from product.enum.catalogue import CatalogueFileFormat

#: How an Excel file older than 2007 starts, and one with a password.
_OLE = b"\xd0\xcf\x11\xe0"
_ZIP = b"PK\x03\x04"

_SEPARATORS = ";,\t"
#: The rows a sheet can have (Excel's own limit): a file that names a later
#: one would be read for ever.
_LAST_ROW = 1_048_576

#: What reading a damaged XLSX raises, in openpyxl and below it.
_DAMAGED = (
    zipfile.BadZipFile,
    zlib.error,
    ParseError,
    DefusedXmlException,
    KeyError,
    IndexError,
    ValueError,
    TypeError,
    AttributeError,
    EOFError,
    NotImplementedError,
    # What openpyxl raises for a file without a workbook in it.
    OSError,
)


class FileRefused(Exception):
    """The whole file cannot be imported, and why, for who uploaded it."""

    def __init__(self, why: StrOrPromise) -> None:
        super().__init__(why)
        self.why = why


class FormulaWithoutResult:
    """A cell with a formula whose result the file does not hold: read as it
    is, it would pass for an empty cell."""


FORMULA_WITHOUT_RESULT = FormulaWithoutResult()

_UNREADABLE = _(
    "The file cannot be read. Open it in your spreadsheet, save it again as "
    "XLSX and upload that."
)

KEYS = frozenset(column.key for column in COLUMNS)


@dataclass(frozen=True)
class Table:
    """The products of a file. *rows* can be read once."""

    #: The headings, lower case, ``""`` for a column without one.
    keys: list[str]
    #: (the row's number in the file, its cells).
    rows: Iterator[tuple[int, Sequence[Any]]]
    #: The ``_meta`` sheet of a file we wrote.
    meta: dict[str, Any] = field(default_factory=dict)


def file_format(start: bytes) -> CatalogueFileFormat:
    """What a file that starts with *start* is read as."""
    if start.startswith(_OLE):
        raise FileRefused(
            _(
                "This is an old Excel file (XLS) or one with a password. Save "
                "it as XLSX without a password and upload that."
            )
        )
    if start.startswith(_ZIP):
        return CatalogueFileFormat.XLSX
    return CatalogueFileFormat.CSV


@contextmanager
def opened(path: Path) -> Generator[Table]:
    """The file at *path* as a :class:`Table`. Raises ``FileRefused``, also
    while its rows are read."""
    with path.open("rb") as file:
        found = file_format(file.read(8))
    if found == CatalogueFileFormat.XLSX:
        with _xlsx(path) as (rows, meta):
            yield _table(rows, meta)
    else:
        yield _table(_csv(path), {})


def _is_blank(cell: Any) -> bool:
    return cell is None or (isinstance(cell, str) and not cell.strip())


def _heading(cell: Any) -> str:
    return "" if _is_blank(cell) else str(cell).strip().lower()


def _table(rows: Iterable[Sequence[Any]], meta: dict[str, Any]) -> Table:
    numbered = (
        (number, row)
        for number, row in enumerate(rows, start=1)
        if not all(map(_is_blank, row))
    )
    first = next(numbered, None)
    if first is None:
        raise FileRefused(_("The file is empty."))
    keys = [_heading(cell) for cell in first[1]]
    while keys and not keys[-1]:
        keys.pop()
    if len(keys) > settings.CATALOGUE_IMPORT_MAX_COLUMNS:
        raise FileRefused(
            _("The file has more than %(limit)d columns.")
            % {"limit": settings.CATALOGUE_IMPORT_MAX_COLUMNS}
        )
    twice = sorted({key for key in keys if key and keys.count(key) > 1})
    if twice:
        raise FileRefused(
            _("Two columns have the same name in the first row: %(names)s.")
            % {"names": ", ".join(twice)}
        )
    return Table(keys=keys, rows=_limited(numbered), meta=meta)


def _limited(
    rows: Iterator[tuple[int, Sequence[Any]]],
) -> Iterator[tuple[int, Sequence[Any]]]:
    for count, row in enumerate(rows, start=1):
        if count > settings.CATALOGUE_IMPORT_MAX_ROWS:
            raise FileRefused(
                _(
                    "The file has more than %(limit)d products. Upload it in "
                    "parts."
                )
                % {"limit": settings.CATALOGUE_IMPORT_MAX_ROWS}
            )
        yield row


def _decoded(content: bytes) -> str:
    """*content* as text: what its byte-order mark says, else UTF-8, else the
    Greek encoding Excel saves a CSV in."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    elif content.startswith(b"\xef\xbb\xbf"):
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8", "cp1253")
    for encoding in encodings:
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\0" not in text:
            return text
    raise FileRefused(_UNREADABLE)


def _csv(path: Path) -> Iterator[list[str]]:
    text = _decoded(path.read_bytes())
    # The longest cell is the file: the default refuses a long description.
    csv.field_size_limit(settings.CATALOGUE_IMPORT_MAX_BYTES)

    def lines(separator: str, *, strict: bool) -> Iterator[list[str]]:
        return csv.reader(
            io.StringIO(text, newline=""), delimiter=separator, strict=strict
        )

    try:
        separator = max(
            _SEPARATORS,
            key=lambda each: len(
                KEYS
                & {
                    _heading(cell)
                    for cell in next(lines(each, strict=False), [])
                }
            ),
        )
        for line in lines(separator, strict=True):
            yield [read_csv_text(cell) for cell in line]
    except csv.Error as error:
        raise FileRefused(_UNREADABLE) from error


def _unpacked_parts(path: Path) -> list[zipfile.ZipInfo]:
    with zipfile.ZipFile(path) as archive:
        parts = archive.infolist()
    if "xl/workbook.xml" not in {part.filename for part in parts}:
        raise FileRefused(_("This is not an Excel (XLSX) or a CSV file."))
    # A part never unpacks to more than it declares: ``zipfile`` stops there.
    if (
        sum(part.file_size for part in parts)
        > settings.CATALOGUE_IMPORT_MAX_UNPACKED_BYTES
    ):
        raise FileRefused(
            _("The file is too large to be read. Upload it in parts.")
        )
    return parts


def _has_formulas(path: Path, parts: Iterable[zipfile.ZipInfo]) -> bool:
    """Whether a sheet may hold a formula. Reading formulas means reading
    the sheet twice, which most files do not need."""
    with zipfile.ZipFile(path) as archive:
        for part in parts:
            if not part.filename.startswith("xl/worksheets/"):
                continue
            with archive.open(part) as sheet:
                tail = b""
                while chunk := sheet.read(1 << 20):
                    if b"<f" in tail + chunk or b":f>" in tail + chunk:
                        return True
                    tail = chunk[-2:]
    return False


def _sheet(workbook: Any) -> Any:
    if PRODUCTS_SHEET in workbook.sheetnames:
        return workbook[PRODUCTS_SHEET]
    if not workbook.worksheets:
        raise FileRefused(_UNREADABLE)
    return workbook.worksheets[0]


def _cells(sheet: Any, *, values_only: bool) -> Iterator[Sequence[Any]]:
    # The size a file states can be wrong, and rows past it would be lost.
    sheet.reset_dimensions()
    return sheet.iter_rows(
        max_row=_LAST_ROW,
        max_col=settings.CATALOGUE_IMPORT_MAX_COLUMNS + 1,
        values_only=values_only,
    )


def _with_formulas(results: Any, formulas: Any) -> Iterator[list[Any]]:
    for with_results, as_written in zip(
        _cells(results, values_only=False),
        _cells(formulas, values_only=False),
        strict=True,
    ):
        yield [
            FORMULA_WITHOUT_RESULT
            if written.data_type == "f"
            and result.value is None
            # A formula whose result is an empty text says so by its type.
            and result.data_type != "str"
            else result.value
            for result, written in zip(with_results, as_written, strict=True)
        ]


def _meta(workbook: Any) -> dict[str, Any]:
    if META_SHEET not in workbook.sheetnames:
        return {}
    rows = workbook[META_SHEET].iter_rows(
        max_row=20, max_col=2, values_only=True
    )
    meta = {str(key): value for key, value in rows if key is not None}
    version = meta.get(VERSION)
    if isinstance(version, int) and version > CONTRACT_VERSION:
        raise FileRefused(
            _(
                "This file was exported by a newer version. Export it again "
                "from this store."
            )
        )
    return meta


@contextmanager
def _xlsx(
    path: Path,
) -> Generator[tuple[Iterator[Sequence[Any]], dict[str, Any]]]:
    to_close: list[Any] = []

    def workbook(*, data_only: bool) -> Any:
        # Given as a file: openpyxl refuses a path by its name. It reads the
        # rows from it later, so it stays open.
        file = path.open("rb")
        to_close.append(file)
        found = load_workbook(file, read_only=True, data_only=data_only)
        to_close.append(found)
        return found

    def refusing(rows: Iterator[Sequence[Any]]) -> Iterator[Sequence[Any]]:
        try:
            for row in rows:
                yield [
                    read_xlsx_text(cell) if isinstance(cell, str) else cell
                    for cell in row
                ]
        except _DAMAGED as error:
            raise FileRefused(_UNREADABLE) from error

    try:
        try:
            parts = _unpacked_parts(path)
            results = workbook(data_only=True)
            meta = _meta(results)
            sheet = _sheet(results)
            rows = (
                _with_formulas(sheet, _sheet(workbook(data_only=False)))
                if _has_formulas(path, parts)
                else _cells(sheet, values_only=True)
            )
        except _DAMAGED as error:
            raise FileRefused(_UNREADABLE) from error
        yield refusing(rows), meta
    finally:
        for each in reversed(to_close):
            each.close()
