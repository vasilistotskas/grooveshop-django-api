"""The files an import gives back, each to be uploaded as it is or corrected.

* the rows of the uploaded file that have errors, with what is wrong;
* what was to be made or changed and was not, once it was applied;
* the values from before it was applied. What an import made stays.

No row is in one that it does not need: a row uploaded a second time would
set a stock again over the sales since.
"""

from __future__ import annotations

from collections.abc import (
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from itertools import batched
from pathlib import Path
from typing import IO, Any

from django.utils.translation import gettext
from openpyxl import Workbook

from product.catalogue import cells, checking, making, reading
from product.catalogue.cells import Cell, Ref, Stored
from product.catalogue.changes import FIELDS, STOCK
from product.catalogue.checked import CLEAR
from product.catalogue.columns import COLUMNS
from product.catalogue.files import (
    PRODUCTS_SHEET,
    STORE_ID,
    STORE_NAME,
    VERSION,
    XLSX_CELL_LENGTH,
    add_meta,
    our_meta,
    too_long,
    utf16_length,
    write_only_workbook,
    xlsx_cell,
    xlsx_text,
)
from product.catalogue.groups import TITLES
from product.catalogue.pictures import KEYS as PICTURES
from product.catalogue.reading import PROBLEM, Table
from product.catalogue.relations import GROUP
from product.enum.catalogue import (
    CatalogueNameKind,
    CatalogueNameState,
    CatalogueRowAction,
    CatalogueRowState,
)
from product.models.catalogue_import import CatalogueImport, CatalogueImportRow
from product.models.product import Product

_CHUNK = 500


def _products(workbook: Workbook, headings: Sequence[str]) -> Any:
    sheet = workbook.create_sheet(PRODUCTS_SHEET)
    sheet.freeze_panes = "C2"
    sheet.append(headings)
    return sheet


# -- the rows with errors ---------------------------------------------------


def _as_uploaded(cell: Any) -> Cell:
    """*cell* to be written again. One whose value is lost is empty: a date
    written as a text would be read as a code or a name."""
    if cell is reading.FORMULA_WITHOUT_RESULT or isinstance(
        cell, date | time | timedelta
    ):
        return None
    if isinstance(cell, bool):
        return int(cell)
    if isinstance(cell, int | float | Decimal) or cell is None:
        return cell
    text = cells.plain(str(cell))
    return None if too_long(text) else text


def _told(problems: Sequence[Mapping[str, Any]]) -> str:
    return " ".join(
        f"{each['column']}: {each['text']}" if each["column"] else each["text"]
        for each in problems
    )


def write_errors(
    this: CatalogueImport, uploaded: AbstractContextManager[Table], to: Path
) -> None:
    """Write the rows of the *uploaded* file that have errors to *to*, as
    they were, with what is wrong with each in a column of its own."""
    problems = {
        number: _told(found)
        for number, found in this.rows.filter(
            action=CatalogueRowAction.ERROR
        ).values_list("number", "problems")
    }
    with uploaded as table, write_only_workbook() as workbook:
        shown = [
            place
            for place, key in enumerate(table.keys)
            if key != PROBLEM
            and (key != checking.COST or this.job.with_cost_price)
        ]
        sheet = _products(
            workbook, [PROBLEM, *(table.keys[place] for place in shown)]
        )
        for line in table.rows:
            if line.number not in problems:
                continue
            values = [
                problems[line.number],
                *(
                    _as_uploaded(line.cells[place])
                    if place < len(line.cells)
                    else None
                    for place in shown
                ),
            ]
            sheet.append(
                [
                    xlsx_cell(
                        sheet,
                        value,
                        cells.CODE.number_format
                        if isinstance(value, str)
                        else "General",
                    )
                    for value in values
                ]
            )
        if STORE_ID in table.meta:
            # Still the file of the store that exported it.
            add_meta(
                workbook,
                {
                    key: table.meta.get(key)
                    for key in (VERSION, STORE_ID, STORE_NAME)
                },
            )
        workbook.save(to)


# -- once it was applied ----------------------------------------------------


def write_before(this: CatalogueImport, to: IO[bytes]) -> None:
    """Write what the import changed, with the values from before."""
    _write(
        this.rows.all().written(),
        to,
        lambda row: [key for key in row.wrote if key not in PICTURES],
        value=0,
    )


def write_not_applied(this: CatalogueImport, to: IO[bytes]) -> None:
    """Write what the import was to make or change and did not, with the
    values it was to set."""

    def keys_of(row: CatalogueImportRow) -> list[str]:
        if row.state == CatalogueRowState.PARTLY:
            return row.left
        if row.action != CatalogueRowAction.CREATE or this.publish_new:
            return list(row.changes)
        # Hidden for the choice at the upload, which is made again.
        return [key for key in row.changes if key != checking.ACTIVE]

    _write(
        this.rows.all().not_written(),
        to,
        keys_of,
        value=1,
        groups=_groups(this),
    )


@dataclass(frozen=True)
class _Groups:
    """The variant groups of an import by the name that ties their rows."""

    #: Those it made: a file that goes on names them by their number, or it
    #: would tie its rows to a second group.
    made: dict[str, int]
    #: The titles it did not get to give, by column.
    titles: dict[str, dict[str, str]]


def _groups(this: CatalogueImport) -> _Groups:
    waiting = this.names.filter(kind=CatalogueNameKind.GROUP).filter(
        state__in=(CatalogueNameState.WAITING, CatalogueNameState.LEFT)
    )
    return _Groups(
        made=making.new_groups(this),
        titles={
            name: {
                f"{TITLES}_{language}": new
                for language, (_before, new) in titles.items()
            }
            for name, titles in waiting.values_list("name", "titles")
        },
    )


def _write(
    rows: Any,
    to: IO[bytes],
    keys_of: Callable[[CatalogueImportRow], Collection[str]],
    *,
    value: int,
    groups: _Groups | None = None,
) -> None:
    """Write the columns ``keys_of(row)`` of each of *rows* with the *value*
    of its change that is asked for, 0 the one before and 1 the one after.
    The other one of a stock is its ``stock_exported``: a sale since then is
    warned of. What was before names other rows by their numbers, as one can
    have been given another name since."""
    used = {
        key
        for row in rows.only(
            "changes", "wrote", "left", "state", "action"
        ).iterator()
        for key in keys_of(row)
    }
    if groups and (GROUP in used or _in_a_titled_group(rows, groups)):
        used.update({GROUP}, *groups.titles.values())
    keys = [
        column.key
        for column in COLUMNS
        if column.key in used and column.key != checking.SKU
    ]
    stock = [checking.EXPORTED] if STOCK in used else []
    with write_only_workbook() as workbook:
        sheet = _products(workbook, [PROBLEM, checking.SKU, *keys, *stock])
        for row, sku, group_id in _with_product(rows):
            given: dict[str, Cell] = {}
            remarks: list[str] = []
            for key in keys_of(row):
                change = row.changes[key]
                kept = change[value]
                if value == 0:
                    kept = (row.by_number or {}).get(key, kept)
                given[key], remark = _to_set(key, kept, change[1 - value])
                if remark:
                    remarks.append(f"{key}: {remark}")
            if STOCK in given:
                given[checking.EXPORTED] = row.changes[STOCK][1 - value]
            if groups and GROUP not in given and group_id is not None:
                # The row leaves its product where it is.
                stays = _number(group_id)
                if stays in groups.titles:
                    given[GROUP] = stays
            if groups and (tie := given.get(GROUP)):
                name = cells.NAME_OR_NUMBER.read(tie)
                if (made := groups.made.get(str(name))) is not None:
                    given[GROUP] = cells.NAME_OR_NUMBER.write(Ref(made))
                given.update(groups.titles.get(str(tie), {}))
            sheet.append(
                [
                    xlsx_cell(sheet, " ".join(remarks) or None, "General"),
                    xlsx_cell(sheet, sku, cells.CODE.number_format),
                    *(
                        xlsx_cell(
                            sheet,
                            given.get(key),
                            checking.KINDS[key].number_format,
                        )
                        for key in (*keys, *stock)
                    ),
                ]
            )
        add_meta(workbook, our_meta())
        workbook.save(to)


def _number(group_id: int) -> str:
    return str(cells.NAME_OR_NUMBER.write(Ref(group_id)))


def _in_a_titled_group(rows: Any, groups: _Groups) -> bool:
    """Whether a product of *rows* is in a group of the store whose title was
    to change."""
    names = map(cells.NAME_OR_NUMBER.read, groups.titles)
    return Product.objects.filter(
        pk__in=rows.values("product_id"),
        variant_group__in=[each.id for each in names if isinstance(each, Ref)],
    ).exists()


def _with_product(
    rows: Any,
) -> Iterator[tuple[CatalogueImportRow, str | None, int | None]]:
    """Each row with the SKU and the variant group its product has now. A new
    product has the SKU of its row, or none and goes by its reference."""
    for chunk in batched(rows.iterator(chunk_size=_CHUNK), _CHUNK):
        now = {
            pk: (sku, group_id)
            for pk, sku, group_id in Product.objects.filter(
                pk__in=[row.product_id for row in chunk]
            ).values_list("pk", "sku", "variant_group_id")
        }
        for row in chunk:
            if row.action == CatalogueRowAction.CREATE:
                yield row, row.changes.get(checking.SKU, (None, None))[1], None
            else:
                yield row, *now.get(row.product_id, (row.code, None))


def _to_set(key: str, kept: Stored, now: Stored) -> tuple[Cell, str]:
    """The cell that gives the column its *kept* value in place of *now*, and
    what to know when no cell can."""
    kind = checking.KINDS[key]
    cell = kind.write(kind.read(kept))
    if cell is None:
        # Every column that names other rows can be emptied.
        if key not in FIELDS or FIELDS[key].clearable:
            return CLEAR, ""
        return None, gettext(
            "This was empty, and a file cannot empty it. It stays as it is."
        )
    if (
        isinstance(cell, str)
        and utf16_length(xlsx_text(cell)) >= XLSX_CELL_LENGTH
    ):
        return None, gettext(
            "This is longer than an Excel cell can hold. Change it on the "
            "product's page."
        )
    if isinstance(cell, str) and not checking.can_be_set(
        key, cell, str(now or "")
    ):
        return None, gettext(
            "A file cannot set this to %(value)s, which looks like something "
            "a spreadsheet did. Change it on the product's page."
        ) % {"value": cell}
    return cell, ""
