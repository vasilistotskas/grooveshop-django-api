"""The files an import gives back, uploaded again."""

from __future__ import annotations

import io
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from djmoney.money import Money
from openpyxl import load_workbook

from order.inventory.stock import StockManager
from product.catalogue import given_back, imports
from product.factories.product import ProductFactory
from product.models import CatalogueImport, Product
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    problems,
    rows_of,
    saved,
    uploaded,
    xlsx_file,
)
from vat.models import Vat


@pytest.fixture
def mug() -> Product:
    vat, _created = Vat.objects.get_or_create(value=Decimal("24.0"))
    product = ProductFactory(
        sku="00123",
        price=Money(Decimal("10.00"), "EUR"),
        discount_percent=Decimal(0),
        vat=vat,
        stock=8,
        mpn="",
        num_images=0,
        translations=[],
    )
    product.translations.all().delete()
    product = Product.objects.get(pk=product.pk)
    product.set_current_language("el")
    product.name = "Κούπα"
    product.save()
    return product


def written(write, this: CatalogueImport) -> bytes:
    file = io.BytesIO()
    write(this, file)
    return file.getvalue()


def sheet_of(content: bytes) -> list[list[Any]]:
    sheet = load_workbook(io.BytesIO(content))["Products"]
    return [list(row) for row in sheet.iter_rows(values_only=True)]


def now(product: Product) -> Product:
    return Product.objects.get(pk=product.pk)


class TestTheRowsWithErrors:
    def report(self, this: CatalogueImport) -> bytes:
        with this.report.open("rb") as file:
            return file.read()

    def test_a_row_that_was_applied_is_not_in_it(self, owner, mug):
        """Uploaded again it would undo the sales since."""
        this = uploaded(
            owner,
            csv_file(
                ["sku", "stock", "stock_exported"],
                ["00123", 15, 10],
                ["nope", 1, 1],
            ),
        )
        assert problems(rows_of(this)[0]) == [("stock", "warning")]
        apply_all(this, owner, skip_errors=True)
        StockManager.set_stock(mug.pk, 12, reason_code="manual_adjustment")

        report = self.report(this)

        assert sheet_of(report) == [
            ["problem", "sku", "stock", "stock_exported"],
            [
                (
                    "sku: No product has this code. To create one, fill in "
                    "its name_el, price, vat too."
                ),
                "nope",
                "1",
                "1",
            ],
        ]
        assert uploaded(owner, report).to_update == 0
        assert now(mug).stock == 12

    def test_there_is_none_for_warnings_alone(self, owner, mug):
        this = uploaded(owner, csv_file(["sku", "price"], ["00123", 0]))

        assert (this.with_warnings, bool(this.report)) == (1, False)

    def test_a_date_is_left_empty(self, owner, mug):
        """As a text it would be the code of the next import."""
        this = uploaded(
            owner,
            xlsx_file(["sku", "mpn"], ["00123", datetime(2026, 12, 10)]),
        )

        report = self.report(this)

        assert sheet_of(report)[1][1:] == ["00123", None]
        [row] = rows_of(uploaded(owner, report))
        assert (row.action, row.changes) == ("UNCHANGED", {})

    def test_it_is_still_the_file_of_its_store(self, owner, mug):
        this = uploaded(
            owner,
            xlsx_file(
                ["sku", "price"],
                ["nope", 5],
                contract_version=1,
                store="another",
                # As the export writes "Shop _x0041_", which is no coded A.
                store_name="Shop _x005F_x0041_",
            ),
        )

        [first] = this.notices
        [again] = uploaded(owner, self.report(this)).notices

        assert first == again
        assert first["text"].startswith(
            "This file was exported from another store, Shop _x0041_."
        )


class TestTheValuesFromBefore:
    WRONG = {
        "sku": "00123",
        "price": 1,
        "vat": 13,
        "stock": 0,
        "mpn": "WRONG",
        "name_el": "Λάθος",
        "name_en": "Wrong",
        "seo_title_el": "Λάθος",
    }

    def test_they_put_back_what_the_import_changed(self, owner, mug):
        Vat.objects.get_or_create(value=Decimal("13.0"))
        content = csv_file(list(self.WRONG), list(self.WRONG.values()))
        this = apply_all(uploaded(owner, content), owner)
        assert (now(mug).price.amount, now(mug).stock) == (1, 0)

        before = written(given_back.write_before, this)

        assert sheet_of(before) == [
            [
                "problem",
                "sku",
                "name_el",
                "name_en",
                "price",
                "vat",
                "stock",
                "seo_title_el",
                "mpn",
                "stock_exported",
            ],
            [
                (
                    "name_en: This was empty, and a file cannot empty it. It "
                    "stays as it is."
                ),
                "00123",
                "Κούπα",
                None,
                10,
                24,
                8,
                "#CLEAR",
                "#CLEAR",
                0,
            ],
        ]
        again = uploaded(owner, before)
        assert (again.with_errors, again.notices) == (0, [])
        apply_all(again, owner)
        back = now(mug)
        assert (
            back.price.amount,
            back.vat.value,
            back.stock,
            back.mpn,
            back.translations.get(language_code="el").name,
        ) == (10, 24, 8, "", "Κούπα")

    def test_a_sale_since_is_told(self, owner, mug):
        this = uploaded(owner, csv_file(["sku", "stock"], ["00123", 20]))
        this = apply_all(this, owner)
        StockManager.set_stock(mug.pk, 17, reason_code="manual_adjustment")

        [row] = rows_of(uploaded(owner, written(given_back.write_before, this)))

        assert row.changes == {"stock": [17, 8]}
        assert row.problems[0]["text"] == (
            "The stock was 20 at the export and is 17 now. The file sets it "
            "to 8."
        )

    def test_only_what_the_import_wrote(self, owner, mug):
        ProductFactory(sku="gone", mpn="", num_images=0)
        this = uploaded(
            owner,
            csv_file(
                ["sku", "mpn", "stock"], ["00123", "M", 9], ["gone", "M", ""]
            ),
        )
        Product.objects.filter(pk=mug.pk).update(mpn="by hand")
        Product.objects.get(sku="gone").delete()
        this = apply_all(this, owner)

        assert sheet_of(written(given_back.write_before, this)) == [
            ["problem", "sku", "stock", "stock_exported"],
            [None, "00123", 8, 9],
        ]
        assert sheet_of(written(given_back.write_not_applied, this)) == [
            ["problem", "sku", "mpn"],
            [None, "00123", "M"],
            [None, "gone", "M"],
        ]

    def test_not_what_someone_had_set_to_the_same_value(self, owner, mug):
        """To put it back would undo their edit."""
        ProductFactory(sku="same", mpn="", num_images=0)
        this = uploaded(
            owner,
            csv_file(
                ["sku", "mpn", "stock"], ["00123", "M", 9], ["same", "M", ""]
            ),
        )
        Product.objects.update(mpn="M")
        this = apply_all(this, owner)

        assert (this.applied, this.partly) == (2, 0)
        assert [(row.wrote, row.left) for row in rows_of(this)] == [
            (["stock"], []),
            ([], []),
        ]
        assert sheet_of(written(given_back.write_before, this)) == [
            ["problem", "sku", "stock", "stock_exported"],
            [None, "00123", 8, 9],
        ]
        assert not this.rows.not_written().exists()

    @pytest.mark.parametrize(
        ("column", "before", "after"),
        [
            ("mpn", "123", "00123"),
            ("mpn", "20000000000", "2E10"),
            ("mpn", "5,20E+12", "M"),
            ("name_el", "#N/A", "Κούπα"),
        ],
    )
    def test_a_value_an_import_would_not_take_is_named(
        self, owner, mug, column, before, after
    ):
        setattr(mug, column.removesuffix("_el"), before)
        mug.save()
        this = uploaded(owner, csv_file(["sku", column], ["00123", after]))
        this = apply_all(this, owner)

        content = written(given_back.write_before, this)

        assert sheet_of(content)[1] == [
            (
                f"{column}: A file cannot set this to {before}, which looks "
                "like something a spreadsheet did. Change it on the "
                "product's page."
            ),
            "00123",
            None,
        ]
        [row] = rows_of(uploaded(owner, content))
        assert (row.action, row.problems) == ("UNCHANGED", [])

    @pytest.mark.parametrize("length", [32_760, 40_000])
    def test_a_text_no_cell_holds_is_told(self, owner, mug, length):
        mug.description = f"<p>{'α' * length}</p>"
        mug.save()
        this = uploaded(
            owner, csv_file(["sku", "description_el"], ["00123", "<p>x</p>"])
        )
        this = apply_all(this, owner)

        [_heading, line] = sheet_of(written(given_back.write_before, this))

        assert line == [
            (
                "description_el: This is longer than an Excel cell can hold. "
                "Change it on the product's page."
            ),
            "00123",
            None,
        ]


def test_what_was_not_applied_goes_on_with_its_file(owner, monkeypatch):
    monkeypatch.setattr(imports, "APPLY_CHUNK", 1)
    for sku in "abc":
        ProductFactory(sku=sku, stock=8, num_images=0)
    this = uploaded(
        owner, csv_file(["sku", "stock"], *([sku, 5] for sku in "abc"))
    )
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    imports.apply_chunk(this.job_id)
    imports.stop(this.job_id)

    rest = written(given_back.write_not_applied, this)

    assert sheet_of(rest) == [
        ["problem", "sku", "stock", "stock_exported"],
        [None, "b", 5, 8],
        [None, "c", 5, 8],
    ]
    apply_all(uploaded(owner, rest), owner)
    assert set(Product.objects.values_list("stock", flat=True)) == {5}


def test_the_file_can_be_saved_by_a_spreadsheet(owner, mug):
    this = uploaded(owner, csv_file(["sku", "mpn"], ["00123", "M"]))
    this = apply_all(this, owner)
    workbook = load_workbook(io.BytesIO(written(given_back.write_before, this)))

    apply_all(uploaded(owner, saved(workbook)), owner)

    assert now(mug).mpn == ""
