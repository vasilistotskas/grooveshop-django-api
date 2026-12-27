"""The product export of a Shopify shop, from the upload to the products."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from product.catalogue import imports
from product.factories.product import ProductFactory
from product.models import CatalogueImport, CatalogueImportRow, Product
from tenant.enum import TenantMembershipRole
from tests.integration.product.catalogue.shops import (
    answered,
    asked,
    of_shopify,
    of_woocommerce,
    rates,
)
from tests.integration.product.catalogue.sites import picture
from tests.integration.product.catalogue.test_admin import client_of
from tests.integration.product.catalogue.test_import_admin import page, text
from tests.integration.product.catalogue.uploads import (
    apply_all,
    rows_of,
    told,
    undone,
)
from tests.utils.staff import store_staff
from vat.models import Vat

pytestmark = pytest.mark.usefixtures("media")

FILES = Path(__file__).parents[3] / "fixtures" / "shopify"
SITE = "https://shop.example.com/cdn"


@pytest.fixture(autouse=True)
def _rates():
    rates()


def after(row: CatalogueImportRow) -> dict[str, Any]:
    """Column to what the row makes of it."""
    return {key: change[1] for key, change in row.changes.items()}


def exported(owner, name: str) -> CatalogueImport:
    return answered(
        owner, (FILES / name).read_bytes(), choices={"may_set_cost": True}
    )


class TestAFileOfItsOwnHeadings:
    @pytest.fixture
    def this(self, owner, sites) -> CatalogueImport:
        sites.there = {
            f"{SITE}/{name}.png": picture(size=10 + place)
            for place, name in enumerate(
                ("mug-1", "mug-2", "tote-all", "tote-red", "tote-blue")
            )
        }
        return exported(owner, "products.csv")

    def test_what_becomes_of_each_row(self, this):
        assert [
            (row.number, row.code, row.action) for row in rows_of(this)
        ] == [
            (2, "MUG-01", "CREATE"),
            (4, "TOTE-R-S", "CREATE"),
            (5, "TOTE-R-M", "CREATE"),
            (6, "TOTE-B-S", "CREATE"),
            (7, "BOOK-01", "CREATE"),
            (8, "CANDLE", "CREATE"),
            (9, "GUIDE-PDF", "LEFT_OUT"),
            (10, "shopify:knitting-guide/Audio", "LEFT_OUT"),
            (11, "GIFT-50", "LEFT_OUT"),
        ]
        assert (this.to_create, this.left_out, this.with_errors) == (6, 3, 0)

    def test_the_older_names_give_the_same_rows(self, owner, this):
        def seen(of_import: CatalogueImport) -> list[Any]:
            return [
                (row.number, row.code, row.action, row.changes, row.problems)
                for row in rows_of(of_import)
            ]

        assert seen(this) == seen(exported(owner, "products_older_names.csv"))

    def test_a_product_with_all_it_can_have(self, this):
        row = rows_of(this)[0]

        assert after(row) == {
            "sku": "MUG-01",
            "external_reference": "shopify:stoneware-mug",
            "name_el": "Stoneware Mug",
            "description_el": "<p>Handmade 300 ml mug.</p>",
            "price": "19.35",
            "discount_percent": "25",
            "vat": "24",
            "cost_price": "6.5",
            "stock": 12,
            "active": 0,
            "category": "Mugs",
            "brand": "ClayWorks",
            "tags": "ceramic | handmade",
            "images": f"{SITE}/mug-1.png | {SITE}/mug-2.png",
            "image_alt_el": "Mug front | Mug side",
            "seo_title_el": "Stoneware Mug SEO",
            "seo_description_el": "Handmade mug for coffee.",
            "gtin": "5201234567894",
            "weight_kg": "0.35",
            "length_cm": "12",
            "width_cm": "9",
            "height_cm": "10",
        }
        assert row.with_vat == [None, "23.99"]

    def test_a_variant_is_a_product_of_a_group(self, this):
        _mug, red, _medium, blue, *_others = rows_of(this)

        assert after(red) == {
            "sku": "TOTE-R-S",
            "external_reference": "shopify:linen-tote/Red/S",
            "name_el": "Linen Tote - Red, S",
            "description_el": "<p>Woven tote bag.</p>",
            "price": "16.13",
            "discount_percent": "0",
            "vat": "24",
            "stock": 5,
            "active": 0,
            "category": "Bags",
            "brand": "WeaveCo",
            "variant_group": "shopify:linen-tote",
            "attributes": "Color: Red; Size: S",
            "tags": "linen",
            "images": (
                f"{SITE}/tote-red.png | {SITE}/tote-all.png | "
                f"{SITE}/tote-blue.png"
            ),
            "image_alt_el": "Red tote | All the totes | Blue tote",
            "mpn": "WV-100",
            "weight_kg": "0.22",
        }
        assert after(blue)["images"].startswith(f"{SITE}/tote-blue.png | ")
        # Shopify writes 0 where nobody gave a weight.
        assert "weight_kg" not in after(blue)

    def test_what_does_not_fit_is_said_of_its_row(self, this):
        book, candle = rows_of(this)[4:6]

        assert after(book)["gtin"] == "9789607037015"
        assert (after(book)["vat"], after(book)["stock"]) == ("0", 0)
        assert [column for column, _why in told(book)] == ["vat", "stock"]
        # Shopify does not count it, whatever number stands beside.
        assert "stock" not in after(candle)
        [(_column, why)] = told(candle)
        assert why.startswith("Shopify does not count the stock")

    def test_what_is_said_of_the_file(self, this):
        assert [notice["text"] for notice in this.notices] == [
            "This is a product export of Shopify.",
            (
                "Products with options that become variant groups: 1. Each of "
                "their variants is a product."
            ),
            (
                'The price per unit is not taken over: "Unit price total '
                'measure" (1), "Unit price total measure unit" (1), "Unit '
                'price base measure" (1), "Unit price base measure unit" (1). '
                "Your store works it out from the net quantity of a product."
            ),
            (
                "Metafields are not taken over: "
                '"Color (product.metafields.shopify.color-pattern)" (1).'
            ),
            (
                "Your store has no place for this, so it is not taken over: "
                '"Product category" (1), "Google Shopping / Condition" (1).'
            ),
            "Pictures are fetched from: shop.example.com (5).",
        ]

    def test_applied_and_uploaded_again_it_changes_nothing(self, owner, this):
        applied = apply_all(this, owner)
        assert (applied.created, applied.failed, applied.pictures_failed) == (
            6,
            0,
            0,
        )
        totes = Product.objects.filter(sku__startswith="TOTE")
        assert len({each.variant_group_id for each in totes}) == 1

        again = exported(owner, "products_older_names.csv")

        assert (again.to_create, again.to_update, again.unchanged) == (0, 0, 6)
        undone(applied, owner)
        assert not Product.objects.exists()


SHIRT = {"URL handle": "shirt", "Option1 value": "S", "SKU": "S"}
MEDIUM = {"Title": "", "Option1 value": "M", "SKU": "M"}


def test_a_code_of_two_variants(owner):
    this = answered(
        owner,
        of_shopify(
            SHIRT | {"Option1 name": "Size"}, SHIRT | MEDIUM | {"SKU": "S"}
        ),
    )

    assert [row.action for row in rows_of(this)] == ["ERROR", "ERROR"]


@pytest.mark.parametrize("cell", ["1,250", "1.250"])
@pytest.mark.parametrize(
    ("heading", "column"),
    [
        ("Price", "price_gross"),
        ("Compare-at price", "discount_percent"),
        ("Cost per item", "cost_price"),
    ],
)
def test_a_price_that_can_be_two_numbers(owner, heading, column, cell):
    [row] = rows_of(
        answered(
            owner,
            of_shopify({"SKU": "A", heading: cell}),
            choices={"may_set_cost": True},
        )
    )

    assert row.action == "ERROR"
    [(where, why)] = told(row)
    assert where == column
    assert why.startswith("Write it without a mark for thousands")


def test_a_part_that_starts_in_the_middle_of_a_product(owner):
    """It gave the product an attribute ``Option 1`` in the place of its
    size."""
    apply_all(
        answered(
            owner,
            of_shopify(SHIRT | {"Option1 name": "Size"}, SHIRT | MEDIUM),
        ),
        owner,
    )

    this = answered(
        owner, of_shopify(SHIRT | MEDIUM | {"Option1 name": ""}, {})
    )

    cut, whole = rows_of(this)
    assert (cut.code, cut.action, cut.changes) == ("M", "ERROR", {})
    [(_column, why)] = told(cut)
    assert why.startswith("The first row of this product is not in the file.")
    assert whole.action == "CREATE"


def test_a_product_that_came_from_woocommerce_before(owner):
    ProductFactory(sku="A", mpn="", external_reference="woo:7", stock=1)

    [row] = rows_of(
        answered(owner, of_shopify({"SKU": "A", "Inventory quantity": "3"}))
    )

    assert (row.action, after(row)["stock"]) == ("UPDATE", 3)
    assert "external_reference" not in row.changes


def test_a_price_answered_without_vat_that_is_the_one_with_it(owner):
    ProductFactory(
        sku="A",
        mpn="",
        price=10,
        discount_percent=0,
        vat=Vat.objects.get(value=24),
    )

    [row] = rows_of(
        answered(
            owner,
            of_shopify({"SKU": "A", "Price": "12.40"}),
            prices_with_vat=False,
        )
    )

    assert told(row)[0] == (
        "price",
        (
            "This is what the product costs with VAT now, and you answered "
            "that the prices are without it. If they are not, upload the file "
            "again."
        ),
    )


def test_only_an_owner_applies_the_cost(tenant, owner):
    this = answered(
        owner,
        of_shopify({"SKU": "A", "Cost per item": "4.50"}),
        choices={"may_set_cost": True},
    )
    admin = store_staff(tenant, role=TenantMembershipRole.ADMIN)

    with pytest.raises(imports.NotNow):
        imports.start_applying(
            this.job_id, admin, skip_errors=False, may_set_cost=False
        )

    apply_all(this, owner)
    assert Product.objects.get(sku="A").cost_price.amount == 4.5


class TestTheWordsOfTheFile:
    @pytest.fixture
    def as_owner(self, owner):
        return client_of(owner)

    def test_what_a_new_product_lacks(self, as_owner, owner):
        this = answered(owner, of_shopify({"SKU": "A", "Price": ""}))

        shown = text(as_owner.get(page(this)))

        [row] = rows_of(this)
        assert told(row) == [
            (
                "sku",
                (
                    "No product has this code. To create one, fill in its Price "
                    "too."
                ),
            )
        ]
        assert "SKU:" in shown
        assert "fill in its Price too" in shown
        # The rows with errors come back in our columns, which name them.
        sheet = load_workbook(this.report.open("rb"))["Products"]
        heading, found = sheet.iter_rows(values_only=True)
        assert dict(zip(heading, found, strict=True))["problem"].startswith(
            "sku: No product has this code."
        )

    def test_the_language_that_the_texts_are_not_in(self, owner):
        [row] = rows_of(
            answered(owner, of_shopify({"SKU": "A"}), language="en")
        )

        assert "fill in its Name (Greek) too" in told(row)[0][1]

    @pytest.mark.parametrize(
        ("content", "theirs", "ours"),
        [
            (
                of_shopify({"SKU": "A", "Variant Barcodes": "X-1"}),
                "Variant Barcodes",
                "MPN:",
            ),
            (
                of_woocommerce({"SKU": "A", "GTIN, UPC, EAN, or ISBN": "1"}),
                "GTIN, UPC, EAN, or ISBN",
                "Barcode (GTIN):",
            ),
        ],
    )
    def test_the_column_beside_a_problem(
        self, as_owner, owner, content, theirs, ours
    ):
        this = answered(owner, content)

        shown = text(as_owner.get(page(this) + "?show=warnings"))

        assert f">{theirs}:</span>" in shown

    def test_the_stock_that_is_set(self, as_owner, owner):
        ProductFactory(sku="A", mpn="", stock=1)
        this = answered(
            owner, of_shopify({"SKU": "A", "Inventory quantity": "3"})
        )

        shown = text(as_owner.get(page(this)))

        assert "will be set to the number in the file" in shown
        assert "stock_exported" not in shown


def test_what_it_asks(owner):
    this = asked(owner, (FILES / "products.csv").read_bytes())

    assert this.source == "SHOPIFY"
    assert this.questions == {
        "taxes": [["taxed", 5], ["untaxed", 1]],
        "attributes": [],
    }
