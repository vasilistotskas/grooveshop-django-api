"""What a spreadsheet lost of another shop's file that was saved as XLSX: a
formula without its result, a code it made a date of, an error."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from product.models import CatalogueImport
from tests.integration.product.catalogue.shops import answered, rates
from tests.integration.product.catalogue.uploads import (
    rows_of,
    told,
    xlsx_file,
)

NO_RESULT = (
    "The cell has a formula without a saved result. Open the file in your "
    "spreadsheet and save it again."
)
A_DATE = (
    "The spreadsheet turned this into a date. Format the cell as text and "
    "write it again."
)
AN_ERROR = "The cell shows a spreadsheet error, not a value."

LOST = [
    # openpyxl writes a formula without a result.
    ('="MUG-"&1', NO_RESULT),
    (datetime(2026, 12, 10), A_DATE),
    ("#N/A", AN_ERROR),
]


@pytest.fixture(autouse=True)
def _rates():
    rates()


def of_woocommerce(owner, *rows: dict[str, Any]) -> CatalogueImport:
    first = {
        "ID": "1",
        "Type": "simple",
        "SKU": "MUG",
        "Name": "Mug",
        "Published": "1",
        "Regular price": "10",
    }
    lines = [first | row for row in rows]
    keys = list(dict.fromkeys(key for line in lines for key in line))
    return answered(
        owner,
        xlsx_file(keys, *([line.get(key) for key in keys] for line in lines)),
    )


class TestWooCommerce:
    @pytest.mark.parametrize(("cell", "why"), LOST)
    @pytest.mark.parametrize("heading", ["SKU", "Name", "Regular price"])
    def test_a_cell_that_is_read(self, owner, heading, cell, why):
        [row] = rows_of(of_woocommerce(owner, {heading: cell}))

        assert row.action == "ERROR"
        assert (heading, why) in told(row)
        assert "object at" not in f"{row.code}{row.changes}"

    def test_one_of_the_product_its_variations_take_from(self, owner):
        parent = {"Type": "variable", "SKU": "TEE", "Name": '="T"&"ee"'}
        child = {"ID": "2", "SKU": "TEE-S", "Type": "variation"}

        [row] = rows_of(
            of_woocommerce(owner, parent, child | {"Parent": "TEE"})
        )

        assert (row.code, row.action) == ("TEE-S", "ERROR")
        assert ("Name", NO_RESULT) in told(row)

    def test_a_date_where_the_file_has_one(self, owner):
        [row] = rows_of(
            of_woocommerce(
                owner,
                {
                    "Sale price": "8",
                    "Date sale price starts": datetime(2026, 1, 2),
                },
            )
        )

        assert row.action == "CREATE"
        assert row.changes["discount_percent"] == [None, "20"]

    def test_a_column_that_is_not_taken_over(self, owner):
        [row] = rows_of(of_woocommerce(owner, {"Purchase note": '="a"&"b"'}))

        assert row.action == "CREATE"
