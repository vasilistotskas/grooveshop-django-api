"""An uploaded catalogue file as rows of cells.

What a spreadsheet does to a file on the way is undone or named here: its
separator and encoding, the blank rows it adds, a formula it never worked out.
What a cell means is ``product.catalogue.checking``.
"""

from __future__ import annotations

import copy
import csv
import io
import zipfile
import zlib
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Self
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from openpyxl.cell.text import Text
from openpyxl.reader.excel import ExcelReader
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from openpyxl.xml.constants import SHARED_STRINGS, SHEET_MAIN_NS
from openpyxl.xml.functions import iterparse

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
#: In one line of a CSV, a description of a product included.
_MOST_SEPARATORS = 100_000
#: The rows a sheet can have (Excel's own limit): a file that names a later
#: one would be read for ever.
_LAST_ROW = 1_048_576

_STRING = f"{{{SHEET_MAIN_NS}}}si"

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

_TOO_LARGE = _("The file is too large to be read. Upload it in parts.")
_TOO_MUCH_BESIDE = _(
    "The file has too much beside the products: cell formats, names or empty "
    "cells. Copy the products alone, as values, to a new file and upload that."
)
_READ_AS_GREEK = _(
    "The file does not say how its letters are written, so it was read as "
    "Greek (Windows-1253). If letters look wrong in the changes, save it as "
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
    #: What was taken for granted to read the file, for who uploaded it.
    remarks: list[StrOrPromise] = field(default_factory=list)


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
        with _xlsx(path) as (rows, meta, remarks):
            yield _table(rows, meta, remarks)
    else:
        text, remarks = _decoded(path.read_bytes())
        yield _table(_csv(text), {}, remarks)


def _is_blank(cell: Any) -> bool:
    return cell is None or (isinstance(cell, str) and not cell.strip())


def _heading(cell: Any) -> str:
    return "" if _is_blank(cell) else str(cell).strip().lower()


def _table(
    rows: Iterable[Sequence[Any]],
    meta: dict[str, Any],
    remarks: list[StrOrPromise],
) -> Table:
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
    return Table(keys=keys, rows=_limited(numbered), meta=meta, remarks=remarks)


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


def _decoded(content: bytes) -> tuple[str, list[StrOrPromise]]:
    """*content* as text: what its byte-order mark says, else UTF-8, else the
    Greek encoding Excel saves a CSV in, which is said: any other old
    encoding reads as wrong Greek letters."""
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
            return text, [_READ_AS_GREEK] if encoding == "cp1253" else []
    raise FileRefused(_UNREADABLE)


def _csv(text: str) -> Iterator[list[str]]:
    # The longest cell is the file: the default refuses a long description.
    csv.field_size_limit(settings.CATALOGUE_IMPORT_MAX_BYTES)

    def narrow(separator: str) -> Iterator[str]:
        # A cell of a list weighs far more than its separator in the file.
        for line in io.StringIO(text, newline=""):
            if line.count(separator) > _MOST_SEPARATORS:
                raise FileRefused(_UNREADABLE)
            yield line

    def lines(separator: str, *, strict: bool) -> Iterator[list[str]]:
        return csv.reader(narrow(separator), delimiter=separator, strict=strict)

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
    if (
        sum(part.file_size for part in parts)
        > settings.CATALOGUE_IMPORT_MAX_UNPACKED_BYTES
    ):
        raise FileRefused(_TOO_LARGE)
    return parts


class _Part:
    """A part of an XLSX that is parsed as it is read. What a parser holds
    of it goes when a row or a text ends (``passed``), so only what is read
    in between is limited: its size, and its elements and attributes, as an
    empty cell of four bytes takes three hundred in memory."""

    def __init__(self, part: Any) -> None:
        self._part = part
        self.passed()

    def read(self, size: int = -1) -> bytes:
        found = self._part.read(size)
        self._bytes += len(found)
        self._marks += found.count(b"<") + found.count(b"=")
        if (
            self._bytes > settings.CATALOGUE_IMPORT_MAX_ROW_BYTES
            or self._marks > settings.CATALOGUE_IMPORT_MAX_ROW_MARKS
        ):
            raise FileRefused(_TOO_MUCH_BESIDE)
        return found

    def passed(self) -> None:
        self._bytes = self._marks = 0

    def close(self) -> None:
        self._part.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_error: object) -> None:
        self.close()


class _Archive(zipfile.ZipFile):
    """The parts of an XLSX, none of which can fill the memory. The limits
    are where openpyxl reads, so they hold whatever a file calls its parts,
    and a picture or another part nobody reads can be of any size."""

    #: The sheet whose rows are being read.
    sheet: _Part

    def read(self, name: Any, pwd: bytes | None = None) -> bytes:
        """A part that is parsed whole: the formats, the names of the sheets.
        It never unpacks to more than it declares: ``zipfile`` stops."""
        if (
            self.getinfo(name).file_size
            > settings.CATALOGUE_IMPORT_MAX_PART_BYTES
        ):
            raise FileRefused(_TOO_MUCH_BESIDE)
        with super().open(name, pwd=pwd) as part:
            return part.read()

    def open(self, name: Any, *args: Any, **kwargs: Any) -> Any:
        self.sheet = _Part(super().open(name, *args, **kwargs))
        return self.sheet


class _Sheet(ReadOnlyWorksheet):
    def _get_size(self) -> None:
        """The size a file states can be wrong, and rows past it would be
        lost. In a file that states none, openpyxl reads all to find it."""


class _Reader(ExcelReader):
    """openpyxl's reader without what an import has no use for."""

    def __init__(self, file: IO[bytes]) -> None:
        super().__init__(file, read_only=True, data_only=True, keep_links=False)
        self.archive = _Archive(file)

    def read_strings(self) -> None:
        """The texts of the cells, which openpyxl keeps with an element
        each."""
        part = self.package.find(SHARED_STRINGS)
        if part is None:
            return
        name = part.PartName[1:]
        if (
            self.archive.getinfo(name).file_size
            > settings.CATALOGUE_IMPORT_MAX_STRINGS_BYTES
        ):
            raise FileRefused(_TOO_LARGE)
        with self.archive.open(name) as source:
            root = None
            for event, node in iterparse(source, events=("start", "end")):
                if root is None:
                    root = node
                elif event == "end" and node.tag == _STRING:
                    if (
                        len(self.shared_strings)
                        == settings.CATALOGUE_IMPORT_MAX_STRINGS
                    ):
                        raise FileRefused(_TOO_LARGE)
                    self.shared_strings.append(Text.from_tree(node).content)
                    root.clear()
                    source.passed()

    def read_properties(self) -> None: ...

    def read_custom(self) -> None: ...

    def read_theme(self) -> None: ...

    def read_worksheets(self) -> None:
        sheets: list[Any] = self.wb._sheets
        sheets.extend(
            _Sheet(self.wb, sheet.name, rel.target, self.shared_strings)
            for sheet, rel in self.parser.find_sheets()
            if rel.target in self.valid_files and "chartsheet" not in rel.Type
        )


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


def _as_formulas(sheet: Any, file: IO[bytes]) -> Any:
    """*sheet* once more, its cells with their formulas and not the results.
    It has the texts and the formats of the first: each is held once."""
    workbook = copy.copy(sheet.parent)
    workbook._data_only = False
    workbook._archive = _Archive(file)
    return _Sheet(
        workbook, sheet.title, sheet._worksheet_path, sheet._shared_strings
    )


def _one_of_many(workbook: Any, sheet: Any) -> list[StrOrPromise]:
    """What to say when the sheet was taken for being the first."""
    if sheet.title == PRODUCTS_SHEET or len(workbook.worksheets) == 1:
        return []
    return [
        _("The file has more than one sheet. Only the first is read: %(name)s.")
        % {"name": sheet.title}
    ]


def _cells(sheet: Any, *, values_only: bool) -> Iterator[Sequence[Any]]:
    for row in sheet.iter_rows(
        max_row=_LAST_ROW,
        max_col=settings.CATALOGUE_IMPORT_MAX_COLUMNS + 1,
        values_only=values_only,
    ):
        sheet.parent._archive.sheet.passed()
        yield row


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
) -> Generator[
    tuple[Iterator[Sequence[Any]], dict[str, Any], list[StrOrPromise]]
]:
    def refusing(rows: Iterator[Sequence[Any]]) -> Iterator[Sequence[Any]]:
        try:
            for row in rows:
                yield [
                    read_xlsx_text(cell) if isinstance(cell, str) else cell
                    for cell in row
                ]
        except _DAMAGED as error:
            raise FileRefused(_UNREADABLE) from error

    # Given as files: openpyxl refuses a path by its name. It reads the rows
    # from them later, so they stay open.
    with path.open("rb") as file, path.open("rb") as again:
        try:
            parts = _unpacked_parts(path)
            reader = _Reader(file)
            reader.read()
            meta = _meta(reader.wb)
            sheet = _sheet(reader.wb)
            rows = (
                _with_formulas(sheet, _as_formulas(sheet, again))
                if _has_formulas(path, parts)
                else _cells(sheet, values_only=True)
            )
        except _DAMAGED as error:
            raise FileRefused(_UNREADABLE) from error
        yield refusing(rows), meta, _one_of_many(reader.wb, sheet)
