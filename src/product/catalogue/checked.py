"""A row of an uploaded file once it is checked: what it would do and what is
wrong with it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models
from django_stubs_ext import StrOrPromise

from product.catalogue.cells import Stored
from product.enum.catalogue import CatalogueRowAction
lazy from product.catalogue.pictures import Picture

#: What empties a field: an empty cell changes nothing.
CLEAR = "#CLEAR"


@dataclass(frozen=True)
class Problem:
    #: The column it is about; ``""`` for the row.
    column: str
    text: str
    #: Whether the row cannot be imported.
    blocks: bool

    def as_json(self) -> dict[str, Any]:
        """As ``CatalogueImportRow.problems`` keeps it."""
        return {
            "column": self.column,
            "text": self.text,
            "blocks": self.blocks,
        }


@dataclass
class Checked:
    """One row of the file and what it would do."""

    number: int
    #: ``reading.Table.called``.
    called: Mapping[str, str]
    code: str = ""
    product_id: int | None = None
    #: Whether its code is no product's yet.
    is_new: bool = False
    #: Column to (what it is, what it would be); a new product was nothing.
    changes: dict[str, tuple[Stored, Stored]] = field(default_factory=dict)
    #: ``changes.beside_of`` of ``changes``.
    beside: dict[str, Stored] = field(default_factory=dict)
    #: Column to what it is, the rows it names by their numbers: one can have
    #: another name when the value is put back.
    by_number: dict[str, Stored] = field(default_factory=dict)
    problems: list[Problem] = field(default_factory=list)
    #: Whether what the row has is no product here.
    is_left_out: bool = False
    #: ``reading.Line.is_sold_out``.
    is_sold_out: bool = False
    #: The pictures it names, when they change something.
    pictures: list[Picture] = field(default_factory=list)
    #: ``pictures.seen`` of the product, with those.
    pictures_seen: dict[str, Any] | None = None
    #: Whether the change can send a price-drop or back-in-stock alert.
    alerts: bool = False
    #: Whether it sets a stock without saying what it was at the export, so the
    #: sales since then are lost.
    sets_stock: bool = False
    #: The price with VAT as it was and as it would be, when it is touched.
    with_vat: tuple[Stored, Stored] | None = None
    #: The columns whose number may have a mark for thousands.
    unsure: set[str] = field(default_factory=set)
    #: (the column, the code) of another product that has the row's code with
    #: zeros before it.
    twin: tuple[str, str] | None = None

    def calls(self, column: str) -> str:
        """What who uploaded the file knows our *column* by."""
        return self.called.get(column, column)

    def error(self, column: str, text: StrOrPromise) -> None:
        self.problems.append(Problem(column, str(text), blocks=True))

    def warning(self, column: str, text: StrOrPromise) -> None:
        self.problems.append(Problem(column, str(text), blocks=False))

    def holds_to(
        self, column: str, model_field: models.Field, value: Any
    ) -> bool:
        """Whether *value* is one *model_field* takes; else it is said."""
        try:
            model_field.clean(value, None)
        except ValidationError as error:
            for message in error.messages:
                self.error(column, message)
            return False
        return True

    @property
    def is_refused(self) -> bool:
        return any(problem.blocks for problem in self.problems)

    @property
    def action(self) -> CatalogueRowAction:
        if self.is_left_out:
            return CatalogueRowAction.LEFT_OUT
        if self.is_refused:
            return CatalogueRowAction.ERROR
        if self.is_new:
            return CatalogueRowAction.CREATE
        if self.changes:
            return CatalogueRowAction.UPDATE
        return CatalogueRowAction.UNCHANGED
