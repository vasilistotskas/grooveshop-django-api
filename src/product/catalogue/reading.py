"""An uploaded catalogue file as rows of cells.

What a spreadsheet does to a file on the way is undone or named here: its
separator and encoding, the blank rows it adds, a formula it never worked out.
What a cell means is ``product.catalogue.checking``.
"""

from __future__ import annotations

import csv
import zipfile
import zlib
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from itertools import islice
from pathlib import Path
from typing import IO, Any, Self
from xml.etree.ElementTree import ParseError
from xml.parsers import expat

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring, iterparse
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from openpyxl.cell.text import Text
from openpyxl.reader.excel import ExcelReader
from openpyxl.styles.numbers import (
    builtin_format_code,
    is_date_format,
    is_timedelta_format,
)
from openpyxl.worksheet._reader import FORMULA_TAG, ROW_TAG, WorkSheetParser
from openpyxl.xml.constants import ARC_STYLE, SHARED_STRINGS, SHEET_MAIN_NS

from product.catalogue.cells import FORMULA_WITHOUT_RESULT
from product.catalogue.columns import COLUMNS, CONTRACT_VERSION
from product.catalogue.files import (
    META_SHEET,
    PRODUCTS_SHEET,
    VERSION,
    read_csv_text,
    read_xlsx_text,
)
from product.catalogue.shopify import headings as shopify
from product.catalogue.woocommerce import headings as woocommerce
from product.enum.catalogue import CatalogueFileFormat
lazy from product.catalogue.checked import Problem

#: The headings of the other shop systems whose files are read as they are.
_OF_OTHERS = (woocommerce, shopify)

#: How an Excel file older than 2007 starts, and one with a password.
_OLE = b"\xd0\xcf\x11\xe0"
_ZIP = b"PK\x03\x04"

_SEPARATORS = ";,\t"
#: The encoding a Greek Excel saves a CSV in.
_GREEK = "cp1253"
#: In one line of a CSV, a description of a product included.
_MOST_SEPARATORS = 100_000
#: The rows a sheet can have (Excel's own limit): a file that names a later
#: one would be read for ever.
_LAST_ROW = 1_048_576

_MAIN = f"{{{SHEET_MAIN_NS}}}"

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


_UNREADABLE = _(
    "The file cannot be read. Open it in your spreadsheet, save it again as "
    "XLSX and upload that."
)

TOO_LARGE = _("The file is too large to be read. Upload it in parts.")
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
#: The heading of what is to be known of a row, in the files an import gives
#: back. It is not read, and no column of who uploads the file.
PROBLEM = "problem"


@dataclass(frozen=True)
class Line:
    """A row of a file. What another shop system wrote was made one of ours
    on the way, and *told* is what there is to say of that."""

    #: The row's number in the file.
    number: int
    cells: Sequence[Any]
    told: Sequence[Problem] = ()
    #: What it calls its product, when that is none here, as *told* says.
    left_out: str = ""
    #: Whether it says that there is none left, and not how many.
    is_sold_out: bool = False


@dataclass(frozen=True)
class Table:
    """The products of a file. *rows* can be read once."""

    #: The headings, lower case, ``""`` for a column without one.
    keys: list[str]
    rows: Iterator[Line]
    #: The ``_meta`` sheet of a file we wrote.
    meta: dict[str, Any] = field(default_factory=dict)
    #: What was taken for granted to read the file, for who uploaded it.
    remarks: Sequence[StrOrPromise] = field(default_factory=list)
    #: The columns that only fill an empty value.
    only_fills: frozenset[str] = frozenset()
    #: The headings as the file has them, in the order of *keys*.
    headings: Sequence[str] = ()
    #: In a file of another shop system, what a merchant who only knows that
    #: file knows each of our columns by. One of ours names them itself.
    called: Mapping[str, str] = field(default_factory=dict)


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
        encoding = _encoding(path)
        remarks = [_READ_AS_GREEK] if encoding == _GREEK else []
        yield _table(enumerate(_csv(path, encoding), start=1), {}, remarks)


def _is_blank(cell: Any) -> bool:
    return cell is None or (isinstance(cell, str) and not cell.strip())


def _heading(cell: Any) -> str:
    return "" if _is_blank(cell) else str(cell).strip()


def _table(
    rows: Iterable[tuple[int, Sequence[Any]]],
    meta: dict[str, Any],
    remarks: Sequence[StrOrPromise],
) -> Table:
    numbered = (
        (number, row) for number, row in rows if not all(map(_is_blank, row))
    )
    first = next(numbered, None)
    if first is None:
        raise FileRefused(_("The file is empty."))
    headings = [_heading(cell) for cell in first[1]]
    while headings and not headings[-1]:
        headings.pop()
    keys = [heading.lower() for heading in headings]
    if (
        len([key for key in keys if key != PROBLEM])
        > settings.CATALOGUE_IMPORT_MAX_COLUMNS
    ):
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
    return Table(
        keys=keys,
        rows=_limited(numbered),
        meta=meta,
        remarks=remarks,
        headings=headings,
    )


def _limited(
    rows: Iterator[tuple[int, Sequence[Any]]],
) -> Iterator[Line]:
    for count, (number, row) in enumerate(rows, start=1):
        if count > settings.CATALOGUE_IMPORT_MAX_ROWS:
            raise FileRefused(
                _(
                    "The file has more than %(limit)d rows. Upload it in "
                    "parts, with all the rows of a product in one of them."
                )
                % {"limit": settings.CATALOGUE_IMPORT_MAX_ROWS}
            )
        yield Line(number, row)


def _encoding(path: Path) -> str:
    """How the letters of the CSV at *path* are written: what its byte-order
    mark says, else UTF-8, else the Greek encoding Excel saves a CSV in, which
    is said: any other old encoding reads as wrong Greek letters."""
    with path.open("rb") as file:
        start = file.read(3)
    if start.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    elif start == b"\xef\xbb\xbf":
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8", _GREEK)
    for encoding in encodings:
        with (
            suppress(UnicodeDecodeError),
            path.open(encoding=encoding, newline="") as file,
        ):
            pieces = iter(partial(file.read, 1 << 16), "")
            if all("\0" not in piece for piece in pieces):
                return encoding
    raise FileRefused(_UNREADABLE)


def _csv(path: Path, encoding: str) -> Iterator[list[str]]:
    # The longest cell is the file: the default refuses a long description.
    csv.field_size_limit(settings.CATALOGUE_IMPORT_MAX_BYTES)

    def narrow(separator: str) -> Iterator[str]:
        # Line by line: one emoji makes every letter of a text take four
        # bytes. And a cell weighs far more than its separator in the file.
        with path.open(encoding=encoding, newline="") as file:
            for line in file:
                if line.count(separator) > _MOST_SEPARATORS:
                    raise FileRefused(_UNREADABLE)
                yield line

    def lines(separator: str, *, strict: bool) -> Iterator[list[str]]:
        return csv.reader(narrow(separator), delimiter=separator, strict=strict)

    def headings(separator: str) -> list[str]:
        """The first row that is not blank."""
        for line in lines(separator, strict=False):
            if not all(map(_is_blank, line)):
                return [_heading(cell).lower() for cell in line]
        return []

    def known(separator: str) -> int:
        first = headings(separator)
        return max(
            len(KEYS & set(first)), *(each.known(first) for each in _OF_OTHERS)
        )

    try:
        separator = max(_SEPARATORS, key=known)
        # What marks a formula there is not what does here, and its own
        # reader takes it away.
        first = headings(separator)
        ours = not any(each.is_export(first) for each in _OF_OTHERS)
        for line in lines(separator, strict=True):
            yield [read_csv_text(cell) for cell in line] if ours else line
    except csv.Error as error:
        raise FileRefused(_UNREADABLE) from error


def _check_parts(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        parts = archive.infolist()
    if "xl/workbook.xml" not in {part.filename for part in parts}:
        raise FileRefused(_("This is not an Excel (XLSX) or a CSV file."))
    if (
        sum(part.file_size for part in parts)
        > settings.CATALOGUE_IMPORT_MAX_UNPACKED_BYTES
    ):
        raise FileRefused(TOO_LARGE)


class _Part:
    """A part of an XLSX that is parsed as it is read. What the parser holds
    of it goes when an element is dropped (``passed``), so only what is read
    in between is limited."""

    def __init__(self, part: Any) -> None:
        self._part = part
        self._held = 0

    def read(self, size: int = -1) -> bytes:
        found = self._part.read(size)
        self._held += len(found)
        if self._held > settings.CATALOGUE_IMPORT_MAX_ROW_BYTES:
            raise FileRefused(_TOO_MUCH_BESIDE)
        return found

    def passed(self) -> None:
        self._held = 0

    def close(self) -> None:
        self._part.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_error: object) -> None:
        self.close()


def _each(source: _Part, tag: str) -> Iterator[Any]:
    """The elements *tag* of *source*, each whole and gone when the next is
    asked for. Whatever else is in the part is dropped as soon as it ends, so
    neither the size of a sheet nor what stands beside its rows is held.

    The elements and attributes are counted as they are parsed, in whatever
    encoding, before a row that has too many is complete. A DTD could add
    some that the file does not have, and no XLSX has one."""
    opened: list[tuple[Any, int]] = []
    held, inside = 0, None
    for event, node in iterparse(
        source, events=("start", "end"), forbid_dtd=True
    ):
        if event == "start":
            opened.append((node, held))
            held += 1 + len(node.attrib)
            if held > settings.CATALOGUE_IMPORT_MAX_ROW_MARKS:
                raise FileRefused(_TOO_MUCH_BESIDE)
            if inside is None and node.tag == tag:
                inside = node
            continue
        _node, before = opened.pop()
        if inside is node:
            yield node
            inside = None
        if inside is None:
            held = before
            source.passed()
            if opened:
                opened[-1][0].remove(node)


def _refuse_dtd(content: bytes) -> None:
    def refuse(*_doctype: object) -> None:
        raise FileRefused(_UNREADABLE)

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    # What is wrong otherwise is openpyxl's to find.
    with suppress(expat.ExpatError):
        parser.Parse(content, True)


class _Archive(zipfile.ZipFile):
    """The parts of an XLSX, none of which can fill the memory. The limits
    are where openpyxl reads, so they hold whatever a file calls its parts,
    and a picture or another part nobody reads can be of any size."""

    def read(self, name: Any, pwd: bytes | None = None) -> bytes:
        """A part that is parsed whole: the formats, the names of the sheets.
        It never unpacks to more than it declares: ``zipfile`` stops."""
        if (
            self.getinfo(name).file_size
            > settings.CATALOGUE_IMPORT_MAX_PART_BYTES
        ):
            raise FileRefused(_TOO_MUCH_BESIDE)
        with super().open(name, pwd=pwd) as part:
            content = part.read()
        _refuse_dtd(content)
        return content

    def open(self, name: Any, *args: Any, **kwargs: Any) -> Any:
        return _Part(super().open(name, *args, **kwargs))


class _Rows(WorkSheetParser):
    """openpyxl's reading of a row, and nothing else of a sheet: it keeps the
    links, the merged cells, the height of every row and the like until the
    sheet ends."""

    def parse(self) -> Iterator[tuple[int, list[dict[str, Any]]]]:
        for row in _each(self.source, ROW_TAG):
            yield self.parse_row(row)
            self.row_dimensions.clear()

    def parse_cell(self, element: Any) -> dict[str, Any]:
        cell = super().parse_cell(element)
        if (
            cell["value"] is None
            # A formula whose result is an empty text says so by its type.
            and cell["data_type"] != "str"
            and element.find(FORMULA_TAG) is not None
        ):
            cell["value"] = FORMULA_WITHOUT_RESULT
        return cell


class _Reader(ExcelReader):
    """openpyxl's reader of what an import needs: the sheets by their names,
    the texts of the cells and which formats are dates."""

    def __init__(self, file: IO[bytes]) -> None:
        super().__init__(file, read_only=True, data_only=True, keep_links=False)
        self.archive = _Archive(file)
        self.read_manifest()
        self.read_strings()
        self.read_workbook()
        self._formats = self._date_formats()
        self.sheets: dict[str, str] = {
            sheet.name: rel.target
            for sheet, rel in self.parser.find_sheets()
            if rel.target in self.valid_files and "chartsheet" not in rel.Type
        }

    def read_strings(self) -> None:
        part = self.package.find(SHARED_STRINGS)
        if part is None:
            return
        name = part.PartName[1:]
        if (
            self.archive.getinfo(name).file_size
            > settings.CATALOGUE_IMPORT_MAX_STRINGS_BYTES
        ):
            raise FileRefused(TOO_LARGE)
        with self.archive.open(name) as source:
            for node in _each(source, f"{_MAIN}si"):
                if (
                    len(self.shared_strings)
                    == settings.CATALOGUE_IMPORT_MAX_STRINGS
                ):
                    raise FileRefused(TOO_LARGE)
                self.shared_strings.append(Text.from_tree(node).content)

    def _date_formats(self) -> dict[str, set[int]]:
        """The formats of a cell that make its number a date or a duration,
        by their place."""
        dates: set[int] = set()
        durations: set[int] = set()
        if ARC_STYLE in self.valid_files:
            styles = fromstring(self.archive.read(ARC_STYLE))
            codes = {
                each.get("numFmtId"): each.get("formatCode")
                for each in styles.iterfind(f"{_MAIN}numFmts/{_MAIN}numFmt")
            }
            for place, each in enumerate(
                styles.iterfind(f"{_MAIN}cellXfs/{_MAIN}xf")
            ):
                number = each.get("numFmtId", "0")
                code = codes.get(number) or builtin_format_code(int(number))
                if is_date_format(code):
                    dates.add(place)
                if is_timedelta_format(code):
                    durations.add(place)
        return {"date_formats": dates, "timedelta_formats": durations}

    def rows(self, sheet: str) -> Iterator[tuple[int, list[Any]]]:
        """The rows the *sheet* has, each with its number. What stands past
        the columns a file can have is in the last place, so it is seen and
        its distance costs nothing."""
        # One more than the columns with ``PROBLEM``.
        most = settings.CATALOGUE_IMPORT_MAX_COLUMNS + 2
        last = 0
        with self.archive.open(self.sheets[sheet]) as source:
            for number, cells in _Rows(
                source,
                self.shared_strings,
                data_only=True,
                epoch=self.wb.epoch,
                **self._formats,
            ).parse():
                if number > _LAST_ROW:
                    return
                if number <= last:
                    raise FileRefused(_UNREADABLE)
                last = number
                width = max((cell["column"] for cell in cells), default=0)
                row = [None] * min(width, most)
                for cell in cells:
                    place, value = min(cell["column"], most), cell["value"]
                    if isinstance(value, str):
                        value = read_xlsx_text(value)
                    if place < most or not _is_blank(value):
                        row[place - 1] = value
                yield number, row


def _meta(reader: _Reader) -> dict[str, Any]:
    if META_SHEET not in reader.sheets:
        return {}
    pairs = (
        # Google Sheets adds rows without a cell.
        (*row, None, None)[:2]
        for _n, row in islice(reader.rows(META_SHEET), 20)
    )
    meta = {str(key): value for key, value in pairs if key is not None}
    version = meta.get(VERSION)
    if isinstance(version, int) and version > CONTRACT_VERSION:
        raise FileRefused(
            _(
                "This file was exported by a newer version. Export it again "
                "from this store."
            )
        )
    return meta


def _products(reader: _Reader) -> tuple[str, list[StrOrPromise]]:
    """The sheet to read, and what to say when it is only the first."""
    if PRODUCTS_SHEET in reader.sheets:
        return PRODUCTS_SHEET, []
    if not reader.sheets:
        raise FileRefused(_UNREADABLE)
    first = next(iter(reader.sheets))
    if len(reader.sheets) == 1:
        return first, []
    return first, [
        _("The file has more than one sheet. Only the first is read: %(name)s.")
        % {"name": first}
    ]


@contextmanager
def _xlsx(
    path: Path,
) -> Generator[
    tuple[Iterator[tuple[int, list[Any]]], dict[str, Any], list[StrOrPromise]]
]:
    def shown(
        rows: Iterator[tuple[int, list[Any]]],
    ) -> Iterator[tuple[int, list[Any]]]:
        try:
            yield from rows
        except _DAMAGED as error:
            raise FileRefused(_UNREADABLE) from error

    # Given as a file: openpyxl refuses a path by its name. The rows are read
    # from it later, so it stays open.
    with path.open("rb") as file:
        try:
            _check_parts(path)
            reader = _Reader(file)
            meta = _meta(reader)
            sheet, remarks = _products(reader)
        except _DAMAGED as error:
            raise FileRefused(_UNREADABLE) from error
        yield shown(reader.rows(sheet)), meta, remarks
