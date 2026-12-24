"""What a row of an uploaded file would do, and what is wrong with it.

Nothing here writes to a product. A chunk of rows is checked with a fixed
number of queries. What only all the rows together show (a code twice, the
groups, the names to create) is asked for once they are checked.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import F, Func, Q, Value
from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.utils.i18n import store_language
from product.catalogue import cells
from product.catalogue.cells import CellError
from product.catalogue.changes import (
    FIELDS,
    FIELDS_OF_NEW,
    PRICE_COLUMNS,
    STOCK,
    Field,
    put,
)
from product.catalogue.checked import CLEAR, Checked
from product.catalogue.columns import COLUMNS, price_with_vat
from product.catalogue.files import XLSX_CELL_LENGTH, csv_text, utf16_length
from product.catalogue.reading import FORMULA_WITHOUT_RESULT
from product.catalogue.related import (
    COLUMNS_OF_OTHERS,
    RELATED,
    TITLES,
    Related,
)
from product.catalogue.relations import ATTRIBUTES, GROUP, HIGHLIGHTS, TAGS
from product.enum.catalogue import CatalogueNameKind
from product.models.product import Product
from product.pricing import service as pricing
from vat.models import Vat

SKU, REFERENCE = "sku", "external_reference"
CODES = (SKU, REFERENCE)
PRICE, GROSS, EXPORTED = "price", "price_gross", "stock_exported"
COST, ACTIVE = "cost_price", "active"
KINDS = {column.key: column.kind for column in COLUMNS}
#: The columns of a file that say something here.
READ = frozenset(
    {
        *FIELDS_OF_NEW,
        *COLUMNS_OF_OTHERS,
        GROSS,
        EXPORTED,
    }
)
#: Those whose change alone makes an import worth the file.
CHANGING = READ - {SKU, EXPORTED}

_CENT = Decimal("0.01")
#: What the price columns of the database hold; no size or weight is more.
_TOO_MUCH = Decimal(10) ** 9
#: What a spreadsheet's own arithmetic adds to a number.
_NOISE = Decimal("0.000001")
_SHORTENED = re.compile(r"\d(?:[.,]\d+)?E\+?\d+", re.IGNORECASE)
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


class _Refused(Exception):
    """A cell with a problem already told."""


class Checker:
    """Checks the rows of one file, a chunk after the other. What it saw is
    kept, so a product or an address named twice is found across chunks."""

    def __init__(
        self,
        keys: Sequence[str],
        *,
        rates: Mapping[Decimal, Vat],
        may_create: frozenset[CatalogueNameKind],
        publish_new: bool,
        from_another_store: bool,
    ) -> None:
        self._keys = keys
        self._rates = rates
        self._publish_new = publish_new
        self._language = store_language()
        self.related = Related(
            may_create=may_create, from_another_store=from_another_store
        )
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
            and KINDS[key] is cells.CODE
            and _SHORTENED.fullmatch(cell.strip())
        ):
            why = _(
                "The spreadsheet shortened this code. Format the cell as "
                "text and write the whole code again."
            )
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
            if isinstance(cell, str) and cell.strip() == CLEAR:
                values[key] = CLEAR
                continue
            try:
                value = self._cell(row, key, cell)
            except _Refused:
                continue
            if value is not None:
                values[key] = value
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
            .prefetch_related("translations", *self._prefetch())
            .with_active_reserved_quantity()
        }
        by_code = {
            code: {
                getattr(product, code): product for product in found.values()
            }
            for code in CODES
        }
        zeros = {
            code: _but_for_zeros(code, wanted[code] - by_code[code].keys())
            for code in CODES
        }
        for row, values in lines:
            product = self._named(row, values, by_code, zeros)
            if product is not None:
                row.product_id = product.pk
                self.named[product.pk].append(row.number)
        return found

    def _prefetch(self) -> Iterable[str]:
        if TAGS in self._keys:
            yield "tags"
        if ATTRIBUTES in self._keys:
            yield "product_attributes"
        if any(key in self._keys for key in HIGHLIGHTS):
            yield "highlights__translations"

    def _named(
        self,
        row: Checked,
        values: dict[str, Any],
        by_code: dict[str, dict[str, Product]],
        zeros: dict[str, dict[str, str]],
    ) -> Product | None:
        """The product of the row. ``None`` for a new one, and where there is
        a problem with its codes."""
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
        if sku and by_sku is None and by_reference is not None:
            row.error(
                SKU,
                _(
                    "The product with this external reference has the SKU "
                    "%(sku)s, and a file does not change a SKU."
                )
                % {"sku": by_reference.sku},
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
            self._new(row, values, zeros)
        elif product.is_deleted:
            row.error("", _("This product was deleted."))
            return None
        return product

    def _new(
        self,
        row: Checked,
        values: dict[str, Any],
        zeros: dict[str, dict[str, str]],
    ) -> None:
        """The row is a new product's, if it has what one needs."""
        codes = [
            code for code in CODES if values.get(code) not in (None, CLEAR)
        ]
        if not codes:
            row.error("", _("The row has no SKU and no external reference."))
            return
        for code in codes:
            if (other := zeros[code].get(values[code])) is not None:
                row.error(
                    code,
                    _(
                        "A product has the code %(code)s: a spreadsheet may "
                        "have changed the zeros it starts with. Write the "
                        "code as it is there."
                    )
                    % {"code": other},
                )
                return
        told = {problem.column for problem in row.problems}
        needed = {
            f"name_{self._language}": {f"name_{self._language}"},
            PRICE: {PRICE, GROSS},
            "vat": {"vat"},
        }
        lacking = [
            key
            for key, given_by in needed.items()
            if given_by.isdisjoint(told)
            and all(values.get(each) in (None, CLEAR) for each in given_by)
        ]
        if lacking:
            row.error(
                codes[0],
                _(
                    "No product has this code. To create one, fill in its "
                    "%(columns)s too."
                )
                % {"columns": ", ".join(lacking)},
            )
            return
        row.is_new = True
        for code in codes:
            self.given[code, values[code]].append(row.number)

    # -- what changes ---------------------------------------------------

    def _change(
        self, row: Checked, product: Product | None, spec: Field, value: Any
    ) -> None:
        """Put the change of one column on *row*, if it is one."""
        now = None if product is None else spec.of(product)
        if value == CLEAR:
            if not spec.clearable:
                row.error(spec.key, _("This cannot be emptied."))
                return
            if product is None:
                return
            value = spec.value(None)
        if value == now:
            return
        if isinstance(value, str) and isinstance(now, str):
            if value == csv_text(now):
                # Our CSV saved again as another kind of file keeps the
                # apostrophe that kept a formula a text.
                return
            if spec.kind is cells.CODE and value == now.lstrip("0"):
                row.warning(
                    spec.key,
                    _(
                        "The spreadsheet removed the zeros this code starts "
                        "with. It is left as it is."
                    ),
                )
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
        value = spec.saved(value)
        if value != now:
            row.changes[spec.key] = (
                None if product is None else spec.stored(now),
                spec.stored(value),
            )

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
        return row.holds_to(spec.key, spec.model_field, value)

    def _price(
        self, row: Checked, product: Product | None, values: dict[str, Any]
    ) -> None:
        """Turn a price with VAT that was changed into the price."""
        gross = values.pop(GROSS, None)
        if gross is None:
            return
        if gross == CLEAR:
            row.error(GROSS, _("This cannot be emptied."))
            return
        gross = self._cents(row, GROSS, gross)
        net = values.get(PRICE)
        if product and gross == cells.MONEY.read(
            price_with_vat(product.price.amount, product.vat.value)
        ):
            # As exported: only the price beside it can say something.
            return
        rate = values.get("vat", product.vat.value if product else None)
        if rate in (None, CLEAR):
            return
        now = FIELDS[PRICE].of(product) if product else None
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

    def _names(self, row: Checked, product: Product | None) -> None:
        """A text in a language needs the name in it: with a translation of
        its own, the page no longer falls back to another language's name."""
        for key in FIELDS.keys() & row.changes.keys():
            language = FIELDS[key].language
            name = f"name_{language}"
            if (
                language
                and name not in row.changes
                and not (product and FIELDS[name].of(product))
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
        values = {
            key: FIELDS_OF_NEW[key].value(after)
            for key, (_before, after) in row.changes.items()
            if key in FIELDS_OF_NEW
        }
        if (rate := values.pop("vat", None)) is not None:
            # Read once for the file, not once for each row.
            product.vat = self._rates[rate]
        try:
            put(product, values)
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
                self._no_earlier_price(row)

    @staticmethod
    def _no_earlier_price(row: Checked) -> None:
        row.warning(
            "discount_percent",
            _(
                "Your store will show no earlier price beside this discount: "
                "there are not 30 days of higher prices on record."
            ),
        )

    def check(
        self, lines: Sequence[tuple[int, Sequence[Any]]]
    ) -> list[Checked]:
        read = [(row, self._values(row, line)) for row, line in _rows(lines)]
        products = self._find(read)
        changed: list[tuple[Checked, Product]] = []
        seen: set[int] = set()
        for row, values in read:
            if row.is_new:
                self._check_new(row, values)
            elif row.product_id is None or row.product_id in seen:
                # A second row of a product is an error of both.
                continue
            else:
                seen.add(row.product_id)
                product = products[row.product_id]
                if self._check_product(row, product, values):
                    changed.append((row, product))
        self._prices(changed)
        return [row for row, _values in read]

    def _check_product(
        self, row: Checked, product: Product, values: dict[str, Any]
    ) -> bool:
        """Whether the row changes *product*, which then has the changes in
        memory."""
        before, was_out = product.final_price.amount, product.stock == 0
        values.pop(SKU, None)
        self._price(row, product, values)
        self._stock(row, product, values)
        self._columns(row, product, values)
        for key in ("slug", REFERENCE):
            if (after := row.changes.get(key, (None, None))[1]) is not None:
                self.given[key, str(after)].append(row.number)
        if not row.changes or not self._whole(row, product):
            return False
        row.alerts = product.final_price.amount < before or (
            was_out and product.stock > 0
        )
        return True

    def _check_new(self, row: Checked, values: dict[str, Any]) -> None:
        self._price(row, None, values)
        values.pop(EXPORTED, None)
        # Shown only when the upload says so, and never one the file hides.
        shown = values.pop(ACTIVE, True)
        if shown == CLEAR:
            row.error(ACTIVE, _("This cannot be emptied."))
        self._columns(row, None, values)
        row.changes[ACTIVE] = (
            None,
            int(self._publish_new and shown is not False),
        )
        if (slug := row.changes.get("slug", (None, None))[1]) is not None:
            self.given["slug", str(slug)].append(row.number)
        if any(problem.blocks for problem in row.problems):
            # Its rate or its price may be what is wrong.
            return
        product = Product()
        if self._whole(row, product) and product.discount_percent > 0:
            self._no_earlier_price(row)

    def _columns(
        self, row: Checked, product: Product | None, values: dict[str, Any]
    ) -> None:
        """Put on *row* what each column changes."""
        related = {key: values.pop(key) for key in RELATED if key in values}
        self.related.highlights(row, product, values)
        group = {
            key: values.pop(key) for key in (GROUP, *TITLES) if key in values
        }
        for key, value in values.items():
            self._change(row, product, FIELDS_OF_NEW[key], value)
        for key, value in related.items():
            self.related.relate(row, product, key, value)
        self.related.group(row, product, group)
        self._names(row, product)
        if row.changes.get(PRICE, (None, None))[1] == "0":
            row.warning(PRICE, _("The price becomes 0."))
        percent = row.changes.get("discount_percent", (None, None))[1]
        if percent is not None and 0 < Decimal(percent) < 1:
            row.warning(
                "discount_percent",
                _("This is less than one percent. For 15 percent write 15."),
            )


def _rows(
    lines: Sequence[tuple[int, Sequence[Any]]],
) -> list[tuple[Checked, Sequence[Any]]]:
    return [(Checked(number), line) for number, line in lines]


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


def _but_for_zeros(code: str, unknown: Iterable[str]) -> dict[str, str]:
    """Of the *unknown* codes, those of digits alone that a product has with
    more or fewer zeros before them, and how it has them."""
    bare = {
        value: value.lstrip("0")
        for value in unknown
        if value.isascii() and value.isdigit() and value.strip("0")
    }
    if not bare:
        return {}
    held = dict(
        Product.objects.annotate(
            bare=Func(F(code), Value("0"), function="LTRIM")
        )
        .filter(bare__in=set(bare.values()))
        .values_list("bare", code)
    )
    return {
        value: held[short] for value, short in bare.items() if short in held
    }
