"""The two files a catalogue is written to.

* XLSX: the Products sheet, the Instructions in the reader's language, the
  Lists of names the store has and a hidden ``_meta`` sheet for the import.
* CSV: as a Greek spreadsheet opens it, with its columns apart and no number
  turned into a date: ``;`` between cells, a decimal comma, UTF-8 with a
  byte-order mark.
"""

from __future__ import annotations

import csv
import logging
import re
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path
from typing import Any

from django import db
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.worksheet._writer import ALL_TEMP_FILES

from admin.export import csv_cell
from product.catalogue import cells
from product.catalogue.cells import Cell
from product.catalogue.columns import (
    CONTRACT_VERSION,
    NOT_IN_THE_FILE,
    Column,
)
from product.catalogue.rows import Row, Shared, vat_rates
from product.enum.catalogue import CatalogueFileFormat
from tenant.credentials import tenant_site_name

logger = logging.getLogger(__name__)

#: What Excel holds in one cell, in UTF-16 units
#: (https://support.microsoft.com/office/excel-specifications-and-limits).
XLSX_CELL_LENGTH = 32_767

PRODUCTS_SHEET = "Products"
META_SHEET = "_meta"
#: Keys of the ``_meta`` sheet that the import reads.
VERSION, STORE_ID, STORE_NAME = "contract_version", "store", "store_name"

CSV_DELIMITER = ";"

#: Apostrophes before a character that starts a formula, with the spaces,
#: quotes and cell ends before them, as ``admin.export.csv_cell`` reads them.
#: The second lookaround and the possessive quantifiers keep a long run linear.
_APOSTROPHES = re.compile(
    r"""(?<![\s";])(?!(?<=')')([\s";]*+)('++)(?=[=+\-@＝＋－＠])"""
)
_CELL_ENDS = frozenset(";\t\r\n")


def _at_cell_starts(value: str, change: Callable[[str], str]) -> str:
    """*value* with *change* applied to the apostrophes where a spreadsheet
    may start a cell."""

    def changed(match: re.Match[str]) -> str:
        before, apostrophes = match.groups()
        if match.start() and _CELL_ENDS.isdisjoint(before):
            return match.group()
        return before + change(apostrophes)

    return _APOSTROPHES.sub(changed, value)


def csv_text(value: str) -> str:
    """*value* as a CSV cell that no spreadsheet runs as a formula.
    ``csv_cell`` marks one with an apostrophe, so an apostrophe that is the
    text's own gets a second: ``read_csv_text`` takes one away."""
    return csv_cell(_at_cell_starts(value, lambda own: f"{own}'"))


def read_csv_text(cell: str) -> str:
    return _at_cell_starts(cell, lambda marked: marked[1:])


def _csv_value(cell: Cell) -> str:
    if cell is None:
        return ""
    if isinstance(cell, str):
        return csv_text(cell)
    if isinstance(cell, Decimal):
        return f"{cell:f}".replace(".", ",")
    return str(cell)


def write_csv(
    path: Path,
    columns: Sequence[Column],
    chunks: Iterable[Sequence[Row]],
    shared: Shared,
) -> int:
    """Write the products of *chunks* to *path*; returns how many texts were
    left out, which a CSV never does."""
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(
            file, delimiter=CSV_DELIMITER, quoting=csv.QUOTE_ALL
        )
        writer.writerow([column.key for column in columns])
        for rows in chunks:
            writer.writerows(
                [
                    _csv_value(column.kind.write(column.value(row)))
                    for column in columns
                ]
                for row in rows
            )
    return 0


#: What an XLSX reads as one character: ``_x0041_`` is an A (ECMA-376,
#: ST_Xstring), so a text that has it by itself is written ``_x005F_x0041_``.
_CODED = re.compile(r"_(?=x[0-9A-Fa-f]{4}_)")
_WRITTEN_OUT = re.compile(r"_x005F_(?=x[0-9A-Fa-f]{4}_)")
#: The control characters Excel writes that way, a carriage return in a cell
#: above all; openpyxl leaves them as they are written.
_CODED_CONTROL = re.compile(r"(?<!_x005F)_x00([01][0-9A-Fa-f])_")


def xlsx_text(value: str) -> str:
    """*value* so that a spreadsheet shows it as it is."""
    return _CODED.sub("_x005F_", value)


def read_xlsx_text(cell: str) -> str:
    shown = _CODED_CONTROL.sub(lambda code: chr(int(code[1], 16)), cell)
    return _WRITTEN_OUT.sub("_", shown)


def utf16_length(text: str) -> int:
    """The length of *text* as Excel counts it."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def too_long(value: Cell) -> bool:
    return (
        isinstance(value, str)
        and utf16_length(xlsx_text(value)) > XLSX_CELL_LENGTH
    )


def xlsx_cell(sheet: Any, value: Cell, number_format: str) -> Any:
    if isinstance(value, str):
        value = xlsx_text(value)
    cell = WriteOnlyCell(sheet, value=value)
    cell.number_format = number_format
    if isinstance(value, str):
        # openpyxl types a text by what it starts with.
        cell.data_type = "s"
    return cell


def _add_sheet(
    workbook: Workbook, title: str, rows: Iterable[Sequence[Cell]]
) -> Any:
    sheet = workbook.create_sheet(title)
    for row in rows:
        sheet.append([xlsx_cell(sheet, value, "General") for value in row])
    return sheet


def _instructions(
    columns: Sequence[Column], texts_left_out: int
) -> list[Sequence[Cell]]:
    rows: list[Sequence[Cell]] = [
        (
            gettext(
                "Each row of the Products sheet is one product. Do not "
                "change the first row: it names the columns."
            ),
        ),
        (),
        (gettext("Column"), gettext("What it is"), gettext("What it holds")),
        *(
            (column.key, column.heading(), str(column.help))
            for column in columns
        ),
        (),
        (gettext("Not in this file:"),),
        *((gettext(what),) for what in NOT_IN_THE_FILE),
    ]
    if texts_left_out:
        rows += [
            (),
            (
                gettext(
                    "Some texts are longer than an Excel cell can hold, so "
                    "their cells are empty. A CSV has them whole, for programs "
                    "other than Excel."
                ),
            ),
        ]
    return rows


def _lists(shared: Shared) -> list[Sequence[Cell]]:
    """The names a cell of each column can hold, a column for each."""
    names: dict[str, list[Cell]] = {
        "vat": [cells.NUMBER.write(rate) for rate in vat_rates()],
        "category": [
            cells.PATH.write(shared.path(pk)) for pk in shared.categories
        ],
        "brand": [
            cells.NAME_OR_NUMBER.write(shared.brands.written(pk))
            for pk in shared.brands
        ],
        "attributes": [
            cells.ATTRIBUTES.write([group])
            for group in shared.named_attributes(
                shared.grouped(shared.attribute_of)
            )
        ],
        "tags": [
            cells.NAMES.write([shared.tags.written(pk)]) for pk in shared.tags
        ],
    }
    return [tuple(names), *zip_longest(*names.values())]


def our_meta() -> dict[str, Cell]:
    return {
        VERSION: CONTRACT_VERSION,
        "languages": ",".join(code for code, _name in settings.LANGUAGES),
        # Which store it is from: its codes may exist in another too.
        STORE_ID: db.connection.schema_name,
        STORE_NAME: tenant_site_name(),
        "exported_at": timezone.now().isoformat(timespec="seconds"),
    }


def add_meta(workbook: Workbook, meta: Mapping[str, Cell]) -> None:
    sheet = _add_sheet(workbook, META_SHEET, meta.items())
    sheet.sheet_state = "hidden"


def _remove_sheet_file(sheet: Any) -> None:
    """Delete the temporary file a write-only *sheet* is still kept in."""
    writer = sheet._writer
    if writer is None or writer.out not in ALL_TEMP_FILES:
        return
    try:
        if not sheet.closed:
            sheet.close()
    except Exception:
        # The export's own error is the one to raise.
        logger.exception("Could not close a sheet of a failed export")
    finally:
        writer.cleanup()


@contextmanager
def write_only_workbook() -> Generator[Workbook]:
    """A workbook written sheet by sheet. openpyxl keeps each in a temporary
    file of its own, which only a completed save removes."""
    workbook = Workbook(write_only=True)
    try:
        yield workbook
    finally:
        for sheet in workbook.worksheets:
            _remove_sheet_file(sheet)


def write_xlsx(
    path: Path,
    columns: Sequence[Column],
    chunks: Iterable[Sequence[Row]],
    shared: Shared,
) -> int:
    """Write the products of *chunks* to *path*; returns how many texts were
    too long for a cell. openpyxl would cut one and an import would then
    store the cut text, so its cell is empty, which changes nothing."""
    texts_left_out = 0
    with write_only_workbook() as workbook:
        products = workbook.create_sheet(PRODUCTS_SHEET)
        products.freeze_panes = "B2"
        products.append([column.key for column in columns])
        for rows in chunks:
            for row in rows:
                written = []
                for column in columns:
                    value = column.kind.write(column.value(row))
                    if too_long(value):
                        texts_left_out += 1
                        value = None
                    written.append(
                        xlsx_cell(products, value, column.kind.number_format)
                    )
                products.append(written)
        _add_sheet(
            workbook,
            gettext("Instructions"),
            _instructions(columns, texts_left_out),
        )
        _add_sheet(
            workbook,
            gettext("Lists"),
            (
                [None if too_long(name) else name for name in row]
                for row in _lists(shared)
            ),
        )
        add_meta(workbook, our_meta())
        workbook.save(path)
    return texts_left_out


WRITERS = {
    CatalogueFileFormat.XLSX: write_xlsx,
    CatalogueFileFormat.CSV: write_csv,
}
