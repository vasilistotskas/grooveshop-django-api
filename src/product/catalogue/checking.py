"""What a row of an uploaded file would change, and what is wrong with it.

Nothing here writes to a product. A chunk of rows is checked with a fixed
number of queries.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Context, Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import F, Func, Q, Value
from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from product.catalogue import cells
from product.catalogue.cells import CellError
from product.catalogue.changes import (
    FIELDS,
    PRICE_COLUMNS,
    STOCK,
    Field,
    Stored,
    prices_beside,
    put,
    stored,
)
from product.catalogue.columns import COLUMNS, price_with_vat
from product.catalogue.files import XLSX_CELL_LENGTH, csv_text, utf16_length
from product.catalogue.reading import FORMULA_WITHOUT_RESULT
from product.enum.catalogue import CatalogueRowAction
from product.models.product import Product
from product.pricing import service as pricing
from vat.models import Vat

SKU, REFERENCE = "sku", "external_reference"
CODES = (SKU, REFERENCE)
PRICE, GROSS, EXPORTED = "price", "price_gross", "stock_exported"
COST = "cost_price"
#: What empties a field: an empty cell changes nothing.
CLEAR = "#CLEAR"

KINDS = {column.key: column.kind for column in COLUMNS}
#: The columns of a file that say something here.
READ = frozenset({*FIELDS, SKU, GROSS, EXPORTED})
#: Those whose change alone makes an import worth the file.
CHANGING = READ - {SKU, EXPORTED}

_CENT = Decimal("0.01")
#: What the price columns of the database hold; no size or weight is more.
_TOO_MUCH = Decimal(10) ** 9
#: What a spreadsheet's own arithmetic adds to a number.
_NOISE = Decimal("0.000001")
#: A long code as every spreadsheet shows it. They all write the ``+``, so
#: ``2E10`` is a code of its own.
_SHORTENED = re.compile(r"\d(?:[.,]\d+)?E\+\d+", re.IGNORECASE)
#: A code that a spreadsheet takes for a number, and how it keeps one.
_NUMBER = re.compile(
    r"\d+(?:[.,]\d+)?(?:E[+-]?\d{1,2})?", re.IGNORECASE | re.ASCII
)
_KEPT = Context(prec=15, rounding=ROUND_DOWN)
_MONTH = (
    "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|"
    "ιαν|φεβ|μαρ|απρ|μα[ιϊΐ]|μάι|ιουν|ιουλ|αυγ|σεπτ?|οκτ|νοε|δεκ"
)
#: What a spreadsheet shows for a code like 10-12, once it is a date.
_DATE = re.compile(
    rf"\d{{1,2}}[-/ ](?:{_MONTH})(?:[-/ ]\d{{2,4}})?|(?:{_MONTH})[-/ ]\d{{2}}"
    r"|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2}(?: 00:00:00)?",
    re.IGNORECASE,
)
#: How Excel shows a cell it could not work out, in English and in Greek.
_CELL_FAILURES = frozenset(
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


SHORTENED_CODE = _(
    "The spreadsheet shortened this code. Format the cell as text and write "
    "the whole code again."
)


@dataclass(frozen=True)
class Problem:
    #: The column it is about; ``""`` for the row.
    column: str
    text: str
    #: Whether the row cannot be imported.
    blocks: bool


@dataclass
class Checked:
    """One row of the file and what it would do."""

    number: int
    code: str = ""
    product_id: int | None = None
    changes: dict[str, tuple[Stored, Stored]] = field(default_factory=dict)
    #: ``changes.prices_beside`` of ``changes``.
    beside: dict[str, Stored] = field(default_factory=dict)
    problems: list[Problem] = field(default_factory=list)
    #: Whether the change can send a price-drop or back-in-stock alert.
    alerts: bool = False
    #: The price with VAT as it was and as it would be, when it is touched.
    with_vat: tuple[Stored, Stored] | None = None
    #: The columns whose number may have a mark for thousands.
    unsure: set[str] = field(default_factory=set)

    def error(self, column: str, text: StrOrPromise) -> None:
        self.problems.append(Problem(column, str(text), blocks=True))

    def warning(self, column: str, text: StrOrPromise) -> None:
        self.problems.append(Problem(column, str(text), blocks=False))

    @property
    def action(self) -> CatalogueRowAction:
        if any(problem.blocks for problem in self.problems):
            return CatalogueRowAction.ERROR
        if self.changes:
            return CatalogueRowAction.UPDATE
        return CatalogueRowAction.UNCHANGED


class _Refused(Exception):
    """A cell with a problem already told."""


class Checker:
    """Checks the rows of one file, a chunk after the other. What it saw is
    kept, so a product or an address named twice is found across chunks."""

    def __init__(
        self, keys: Sequence[str], *, rates: Mapping[Decimal, Vat]
    ) -> None:
        self._keys = keys
        self._rates = rates
        #: Product id to the rows that name it.
        self.named: dict[int, list[int]] = defaultdict(list)
        #: (column, value) to the rows that give it, for what is unique.
        self.given: dict[tuple[str, str], list[int]] = defaultdict(list)

    # -- cells ----------------------------------------------------------

    def _cell(self, row: Checked, key: str, cell: Any) -> Any:
        """The value of *cell* in column *key*; ``None`` when it is empty.
        Raises ``_Refused`` once the problem is on *row*."""
        why: StrOrPromise | None = None
        if cell is FORMULA_WITHOUT_RESULT:
            why = _(
                "The cell has a formula without a saved result. Open the "
                "file in your spreadsheet and save it again."
            )
        elif isinstance(cell, date | time | timedelta):
            why = _(
                "The spreadsheet turned this into a date. Format the cell as "
                "text and write it again."
            )
        elif isinstance(cell, str) and cell.strip().upper() in _CELL_FAILURES:
            why = _("The cell shows a spreadsheet error, not a value.")
        elif (
            isinstance(cell, str)
            and KINDS[key] is cells.TEXT
            and utf16_length(cell) == XLSX_CELL_LENGTH
        ):
            why = _(
                "The text is exactly as long as Excel can hold, so its end "
                "was probably cut off."
            )
        if why is not None:
            row.error(key, why)
            raise _Refused
        if cell is None or (isinstance(cell, str) and not cell.strip()):
            return None
        try:
            value = KINDS[key].read(cell)
        except CellError as error:
            row.error(key, error.why)
            raise _Refused from error
        return value.strip() if KINDS[key] is cells.CODE else value

    def _values(self, row: Checked, line: Sequence[Any]) -> dict[str, Any]:
        """What *line* gives, by column: ``CLEAR`` or a value; a column
        whose cell is empty or refused is not there."""
        values: dict[str, Any] = {}
        for key, cell in zip(self._keys, line, strict=False):
            if key not in READ:
                continue
            if isinstance(cell, str) and cell.strip().upper() == CLEAR:
                values[key] = CLEAR
                continue
            try:
                value = self._cell(row, key, cell)
            except _Refused:
                continue
            if value is not None:
                values[key] = value
            if KINDS[key] is cells.MEASURE and cells.may_be_thousands(cell):
                row.unsure.add(key)
        extra = line[len(self._keys) :]
        if any(cell is not None and str(cell).strip() for cell in extra):
            row.error(
                "",
                _(
                    "The row has more cells than the first row, so a "
                    "separator may be inside a text."
                ),
            )
        return values

    # -- the product ----------------------------------------------------

    def _find(
        self, lines: Sequence[tuple[Checked, dict[str, Any]]]
    ) -> dict[int, Product]:
        """Set the product of each row, by its codes; returns them by id."""
        wanted = {
            code: {
                values[code]
                for _row, values in lines
                if values.get(code) not in (None, CLEAR)
            }
            for code in CODES
        }
        found = {
            product.pk: product
            for product in Product.objects.filter(
                Q(sku__in=wanted[SKU])
                | Q(external_reference__in=wanted[REFERENCE])
            )
            .select_related("vat")
            .prefetch_related("translations")
            .with_active_reserved_quantity()
        }
        by_code = {
            code: {
                getattr(product, code): product for product in found.values()
            }
            for code in CODES
        }
        for row, values in lines:
            product = self._named(row, values, by_code)
            if product is not None:
                row.product_id = product.pk
                self.named[product.pk].append(row.number)
        return found

    def _named(
        self,
        row: Checked,
        values: dict[str, Any],
        by_code: dict[str, dict[str, Product]],
    ) -> Product | None:
        sku, reference = values.get(SKU), values.get(REFERENCE)
        row.code = str(next((code for code in (sku, reference) if code), ""))
        if sku == CLEAR:
            row.error(SKU, _("This cannot be emptied."))
            return None
        if any(problem.column in CODES for problem in row.problems):
            return None
        by_sku = by_code[SKU].get(sku) if sku else None
        by_reference = (
            by_code[REFERENCE].get(reference)
            if reference not in (None, CLEAR)
            else None
        )
        if sku and by_sku is None:
            row.error(
                SKU,
                SHORTENED_CODE
                if _SHORTENED.fullmatch(sku)
                else _(
                    "No product has this SKU. A spreadsheet may have removed "
                    "zeros from its start."
                )
                if sku.isdigit()
                else _("No product has this SKU."),
            )
            return None
        if by_sku is not None and by_reference not in (None, by_sku):
            row.error(
                REFERENCE,
                _(
                    "This is the external reference of another product than "
                    "the one with this SKU."
                ),
            )
            return None
        product = by_sku or by_reference
        if product is None:
            row.error(
                "",
                SHORTENED_CODE
                if reference and _SHORTENED.fullmatch(reference)
                else _("No product has this external reference.")
                if reference not in (None, CLEAR)
                else _("The row has no SKU and no external reference."),
            )
        elif product.is_deleted:
            row.error("", _("This product was deleted."))
            return None
        return product

    # -- what changes ---------------------------------------------------

    def _change(
        self, row: Checked, product: Product, spec: Field, value: Any
    ) -> None:
        """Put the change of one column on *row*, if it is one."""
        now = spec.of(product)
        if value == CLEAR:
            if not spec.clearable:
                row.error(spec.key, _("This cannot be emptied."))
                return
            value = spec.value(None)
        if value == now:
            return
        if isinstance(value, str) and isinstance(now, str):
            if value == csv_text(now):
                # Our CSV saved again as another kind of file keeps the
                # apostrophe that kept a formula a text.
                return
            if spec.kind is cells.CODE and not self._is_code(
                row, spec, now, value
            ):
                return
        if spec.kind is cells.MONEY and value is not None:
            value = self._cents(row, spec.key, value)
            if value == now:
                return
        if isinstance(value, int | Decimal) and value < 0:
            row.error(spec.key, _("Write a number from 0 up."))
            return
        if not self._is_valid(row, spec, value):
            return
        if spec.key in row.unsure:
            row.warning(
                spec.key,
                _("This is read as %(read)s and not as %(other)s.")
                % {
                    "read": number_format(value),
                    "other": number_format(cells.NUMBER.read(value * 1000)),
                },
            )
        row.changes[spec.key] = (spec.stored(now), spec.stored(value))

    @staticmethod
    def _is_code(row: Checked, spec: Field, now: str, value: str) -> bool:
        """Whether *value* is a new code and not what a spreadsheet made of
        one. Says so on *row* when it is not, or may not be."""
        if value.replace(",", ".") == _as_a_number(now):
            row.warning(
                spec.key,
                _(
                    "A spreadsheet took this code for a number. It is left "
                    "as it is: %(code)s."
                )
                % {"code": now},
            )
            return False
        if _SHORTENED.fullmatch(value):
            row.error(spec.key, SHORTENED_CODE)
            return False
        if _DATE.fullmatch(value):
            row.warning(
                spec.key,
                _(
                    "This looks like a date. A spreadsheet makes one of a "
                    "code such as 10-12."
                ),
            )
        return True

    def _cents(self, row: Checked, key: str, value: Decimal) -> Decimal:
        rounded = value.quantize(_CENT, rounding=ROUND_HALF_UP)
        if abs(rounded - value) > _NOISE:
            row.warning(
                key,
                _("%(given)s is rounded to %(rounded)s.")
                % {
                    "given": number_format(value),
                    "rounded": number_format(rounded),
                },
            )
        return cells.MONEY.read(rounded)

    def _is_valid(self, row: Checked, spec: Field, value: Any) -> bool:
        if spec.key == "vat":
            if value not in self._rates:
                row.error(spec.key, _("Your store has no such VAT rate."))
                return False
            return True
        if value is None:
            return True
        if spec.kind in (cells.MONEY, cells.MEASURE):
            if value >= _TOO_MUCH:
                row.error(spec.key, cells.TOO_LARGE)
                return False
            return True
        try:
            spec.model_field.clean(value, None)
        except ValidationError as error:
            for message in error.messages:
                row.error(spec.key, message)
            return False
        return True

    def _price(
        self, row: Checked, product: Product, values: dict[str, Any]
    ) -> None:
        """Turn a price with VAT that was changed into the price."""
        gross = values.pop(GROSS, None)
        if gross == CLEAR:
            row.error(GROSS, _("This cannot be emptied."))
            return
        if gross is not None:
            gross = self._cents(row, GROSS, gross)
        net, now = values.get(PRICE), FIELDS[PRICE].of(product)
        gross_now = cells.MONEY.read(
            price_with_vat(product.price.amount, product.vat.value)
        )
        rate = values.get("vat", product.vat.value)
        if gross in (None, gross_now):
            # As exported: only the price beside it can say something.
            if net == gross_now != now:
                row.warning(
                    PRICE,
                    _(
                        "This is what the product costs with VAT now, and "
                        "this column is without VAT. A price with VAT goes "
                        "in price_gross."
                    ),
                )
            if gross is not None and net in (None, now) and rate in self._rates:
                shown = price_with_vat(now, rate)
                if shown != gross:
                    row.warning(
                        GROSS,
                        _(
                            "The VAT rate changes and the price without VAT "
                            "stays, so the price with VAT becomes %(shown)s "
                            "and not %(given)s."
                        )
                        % {
                            "shown": number_format(shown, 2),
                            "given": number_format(gross, 2),
                        },
                    )
            return
        if rate == CLEAR:
            return
        if not self._is_valid(row, FIELDS["vat"], rate):
            # Told, and no price can be worked out with it.
            values.pop("vat", None)
            return
        if net is not None and net != now:
            if net == CLEAR or price_with_vat(net, rate) != gross:
                row.error(
                    GROSS,
                    _(
                        "The price and the price with VAT do not agree. "
                        "Change one of them and leave the other empty."
                    ),
                )
            return
        net = (gross * 100 / (100 + rate)).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
        back = price_with_vat(net, rate)
        if back != gross:
            row.warning(
                GROSS,
                _(
                    "The price without VAT is kept to the cent, so shoppers "
                    "will see %(shown)s and not %(given)s."
                )
                % {
                    "shown": number_format(back),
                    "given": number_format(gross, 2),
                },
            )
        values[PRICE] = net

    def _stock(
        self, row: Checked, product: Product, values: dict[str, Any]
    ) -> None:
        """Leave a stock nobody changed in the file as it is now."""
        exported, given = values.pop(EXPORTED, None), values.get(STOCK)
        if given in (None, CLEAR):
            return
        if exported == given:
            del values[STOCK]
            return
        if exported not in (None, CLEAR, product.stock):
            row.warning(
                STOCK,
                _(
                    "The stock was %(exported)s at the export and is "
                    "%(now)s now. The file sets it to %(given)s."
                )
                % {"exported": exported, "now": product.stock, "given": given},
            )
        held = product.active_reserved_quantity
        if 0 <= given < held:
            row.warning(
                STOCK,
                _("Open checkouts hold %(held)s of this product.")
                % {"held": held},
            )

    def _zeros(
        self,
        row: Checked,
        values: dict[str, Any],
        longer: dict[str, dict[str, str]],
    ) -> None:
        """Say when another product has the code the row goes by with zeros
        before it: a spreadsheet may have taken them away."""
        code = SKU if values.get(SKU) else REFERENCE
        other = longer[code].get(values[code])
        if other is not None and row.changes:
            row.warning(
                code,
                _(
                    "Another product has the code %(code)s. If a spreadsheet "
                    "removed its zeros, this row is about that one."
                )
                % {"code": other},
            )

    def _names(self, row: Checked, product: Product) -> None:
        """A text in a language needs the name in it: with a translation of
        its own, the page no longer falls back to another language's name."""
        for key in row.changes:
            language = FIELDS[key].language
            name = f"name_{language}"
            if (
                language
                and name not in row.changes
                and not FIELDS[name].of(product)
            ):
                row.error(
                    name,
                    _(
                        "Write the name in this language too: the product "
                        "has none."
                    ),
                )
                return

    def _whole(self, row: Checked, product: Product) -> bool:
        """Put the row's changes on *product* in memory, for the rules that
        look at more than one field."""
        rate = row.changes.get("vat")
        if rate is not None:
            # Read once for the file, not once for each row.
            product.vat = self._rates[FIELDS["vat"].value(rate[1])]
        try:
            put(
                product,
                row.changes,
                [key for key in row.changes if key != "vat"],
            )
        except ValidationError as error:
            by_field = {
                spec.model_field.name: spec.key for spec in FIELDS.values()
            }
            for name, messages in error.message_dict.items():
                for message in messages:
                    row.error(by_field.get(name, ""), message)
            return False
        return True

    def _prices(self, changed: list[tuple[Checked, Product]]) -> None:
        """Say which reductions no "was" price can stand beside yet."""
        priced = [
            (row, product)
            for row, product in changed
            if product.discount_percent > 0
            and not row.changes.keys().isdisjoint(PRICE_COLUMNS)
        ]
        plans = pricing.preview_plans([product for _row, product in priced])
        for (row, _product), plan in zip(priced, plans, strict=True):
            if plan.prior_price is None:
                row.warning(
                    "discount_percent",
                    _(
                        "Your store will show no earlier price beside this "
                        "discount: there are not 30 days of higher prices "
                        "on record."
                    ),
                )

    def check(
        self, lines: Sequence[tuple[int, Sequence[Any]]]
    ) -> list[Checked]:
        read = [(row, self._values(row, line)) for row, line in _rows(lines)]
        products = self._find(read)
        longer = {
            code: _with_zeros(code, [values.get(code) for _row, values in read])
            for code in CODES
        }
        changed: list[tuple[Checked, Product]] = []
        seen: set[int] = set()
        for row, values in read:
            if row.product_id is None or row.product_id in seen:
                # A second row of a product is an error of both.
                continue
            seen.add(row.product_id)
            product = products[row.product_id]
            before = product.final_price.amount
            gross = price_with_vat(product.price.amount, product.vat.value)
            self._price(row, product, values)
            self._stock(row, product, values)
            for key, value in values.items():
                if key != SKU:
                    self._change(row, product, FIELDS[key], value)
            self._names(row, product)
            self._zeros(row, values, longer)
            for key in ("slug", REFERENCE):
                if (after := row.changes.get(key, (None, None))[1]) is not None:
                    self.given[key, str(after)].append(row.number)
            if row.changes.get(PRICE, (None, None))[1] == "0":
                row.warning(PRICE, _("The price becomes 0."))
            if (
                "discount_percent" in row.changes
                and 0
                < FIELDS["discount_percent"].value(
                    row.changes["discount_percent"][1]
                )
                < 1
            ):
                row.warning(
                    "discount_percent",
                    _(
                        "This is less than one percent. For 15 percent write 15."
                    ),
                )
            row.beside = prices_beside(product, row.changes)
            was_on_sale, was_out = product.is_purchasable, product.stock == 0
            if not row.changes or not self._whole(row, product):
                continue
            if not row.changes.keys().isdisjoint((PRICE, "vat")):
                after = price_with_vat(product.price.amount, product.vat.value)
                row.with_vat = (
                    stored(cells.MONEY.write(gross)),
                    stored(cells.MONEY.write(after)),
                )
            row.alerts = _can_be_news(
                product, before if was_on_sale else None, was_out=was_out
            )
            changed.append((row, product))
        self._prices(changed)
        return [row for row, _values in read]


def _rows(
    lines: Sequence[tuple[int, Sequence[Any]]],
) -> list[tuple[Checked, Sequence[Any]]]:
    return [(Checked(number), line) for number, line in lines]


def _can_be_news(
    product: Product, price_before: Decimal | None, *, was_out: bool
) -> bool:
    """Whether shoppers can be told of *product* as the row leaves it, by the
    rule of ``product.news``: only while it is on sale, and when it returns
    against what they saw last. *price_before* is ``None`` when it returns.
    A promotion can still keep a price from being lower."""
    if not product.is_purchasable:
        return False
    if price_before is None:
        price_before = product.off_sale_own_price
        was_out = product.off_sale_stock == 0
    return (
        price_before is not None and product.final_price.amount < price_before
    ) or (was_out and product.stock > 0)


def _as_a_number(code: str) -> str | None:
    """What is left of *code* in a spreadsheet that takes it for a number:
    ``00123`` is 123, ``2E10`` is 20000000000, and past fifteen digits there
    are zeros."""
    if not _NUMBER.fullmatch(code):
        return None
    number = _KEPT.create_decimal(code.replace(",", "."))
    return f"{number.normalize(_KEPT):f}"


def can_be_set(key: str, cell: str, now: str) -> bool:
    """Whether an import takes the text *cell* for what it says, in a column
    that holds *now*, and not for something a spreadsheet did."""
    return not (
        cell.strip().upper() in {*_CELL_FAILURES, CLEAR}
        or cell == csv_text(now)
        or (
            KINDS[key] is cells.CODE
            and (
                _SHORTENED.fullmatch(cell)
                or cell.replace(",", ".") == _as_a_number(now)
            )
        )
    )


def _with_zeros(code: str, given: Iterable[Any]) -> dict[str, str]:
    """Of the codes *given*, those of digits alone that a product has with
    zeros before them, and how it has them."""
    digits = {
        value
        for value in given
        if value and value.isascii() and value.isdigit() and value[0] != "0"
    }
    if not digits:
        return {}
    return dict(
        Product.objects.exclude_deleted()
        .annotate(bare=Func(F(code), Value("0"), function="LTRIM"))
        .filter(bare__in=digits)
        .exclude(**{code: F("bare")})
        .values_list("bare", code)
    )


def taken(values: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """Of the (column, value) pairs, those a product has already."""
    by_column: dict[str, set[str]] = defaultdict(set)
    for column, value in values:
        by_column[column].add(value)
    return {
        (column, value)
        for column, wanted in by_column.items()
        for value in Product.objects.filter(
            **{f"{column}__in": wanted}
        ).values_list(column, flat=True)
    }
