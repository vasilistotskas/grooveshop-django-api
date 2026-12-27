"""The product export of a Shopify shop, end to end."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from product.catalogue import imports
from product.models import CatalogueImport, CatalogueImportRow, Product
from tenant.enum import TenantMembershipRole
from tests.integration.product.catalogue.shops import asked, rates
from tests.integration.product.catalogue.sites import picture
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    rows_of,
    told,
)
from tests.utils.staff import store_staff

pytestmark = pytest.mark.usefixtures("media")

FIXTURES = Path(__file__).parents[3] / "fixtures" / "shopify"

SHOPIFY_ANSWERS: dict[str, Any] = {
    "prices_with_vat": True,
    "vat": {
        "taxed": "24.0",
        "untaxed": "0.0",
        "unknown": "24.0",
    },
    "language": "el",
    "brand_attribute": "",
}


@pytest.fixture(autouse=True)
def _rates():
    rates()


def _answered(
    user, content: bytes, choices: dict[str, Any] | None = None, **answers: Any
) -> CatalogueImport:
    this = asked(user, content, **(choices or {}))
    imports.answer(
        this.job_id, SHOPIFY_ANSWERS | answers, create_structure=True
    )
    assert imports.check(this.job_id) is True
    return CatalogueImport.objects.select_related("job").get(pk=this.pk)


def _after(row: CatalogueImportRow) -> dict[str, Any]:
    return {key: change[1] for key, change in row.changes.items()}


def _said(this: CatalogueImport) -> str:
    return "\n".join(notice["text"] for notice in this.notices)


def _of_shopify(*rows: dict[str, str]) -> bytes:
    base = [
        "URL handle",
        "Title",
        "Option1 name",
        "Option1 value",
        "SKU",
        "Price",
        "Charge tax",
        "Status",
        "Published on online store",
    ]
    keys = list(dict.fromkeys([*base, *(key for row in rows for key in row)]))
    default = {
        "Option1 name": "Title",
        "Option1 value": "Default Title",
        "Price": "10.00",
        "Charge tax": "true",
        "Status": "active",
        "Published on online store": "true",
    }
    lines = []
    for idx, row in enumerate(rows):
        merged = (
            default
            | {"URL handle": f"item-{idx}", "Title": f"Item {idx}"}
            | row
        )
        lines.append([merged.get(key, "") for key in keys])
    return csv_file(keys, *lines, separator=",")


def _seed_fixture_images(sites) -> None:
    urls = (
        "https://shop.example.com/cdn/mug-1.png",
        "https://shop.example.com/cdn/mug-2.png",
        "https://shop.example.com/cdn/tote-all.png",
        "https://shop.example.com/cdn/tote-red.png",
        "https://shop.example.com/cdn/tote-blue.png",
    )
    sites.there = {url: picture(size=10 + idx) for idx, url in enumerate(urls)}


class TestFixtureFiles:
    @pytest.fixture
    def this(self, owner, sites) -> CatalogueImport:
        _seed_fixture_images(sites)
        return _answered(
            owner,
            (FIXTURES / "products_new.csv").read_bytes(),
            choices={"may_set_cost": True},
        )

    def test_what_becomes_of_each_row(self, this):
        assert [
            (row.number, row.code, row.action) for row in rows_of(this)
        ] == [
            (2, "MUG-01", "CREATE"),
            (4, "TOTE-R-S", "CREATE"),
            (5, "TOTE-R-M", "CREATE"),
            (6, "TOTE-B-S", "CREATE"),
            (7, "BOOK-01", "CREATE"),
            (8, "GIFT-50", "LEFT_OUT"),
        ]
        assert (this.to_create, this.left_out, this.with_errors) == (5, 1, 0)

    def test_old_and_new_headings_give_the_same_rows(self, owner, this):
        def seen(of_import: CatalogueImport) -> list[Any]:
            return [
                (row.number, row.code, row.action, row.changes, row.problems)
                for row in rows_of(of_import)
            ]

        other = _answered(
            owner,
            (FIXTURES / "products_old.csv").read_bytes(),
            choices={"may_set_cost": True},
        )

        assert seen(this) == seen(other)

    def test_default_title_product_and_more_pictures_than_variants(self, this):
        mug = rows_of(this)[0]

        assert _after(mug) == {
            "sku": "MUG-01",
            "external_reference": "shopify:stoneware-mug",
            "name_el": "Stoneware Mug",
            "description_el": "<p>Handmade 300 ml ceramic mug.</p>",
            "price": "19.35",
            "discount_percent": "25",
            "vat": "24",
            "cost_price": "6.5",
            "stock": 12,
            "active": 0,
            "category": "Mugs",
            "brand": "ClayWorks",
            "tags": "ceramic | handmade",
            "images": (
                "https://shop.example.com/cdn/mug-1.png | "
                "https://shop.example.com/cdn/mug-2.png"
            ),
            "image_alt_el": "Mug front | Mug side",
            "seo_title_el": "Stoneware Mug SEO",
            "seo_description_el": "Handmade ceramic mug for coffee.",
            "gtin": "5201234567894",
            "weight_kg": "0.35",
            "length_cm": "12",
            "width_cm": "9",
            "height_cm": "10",
        }
        assert "variant_group" not in _after(mug)

    def test_variant_group_puts_variant_image_first_and_warns_on_mpn(
        self, this
    ):
        red_s, red_m, blue_s = rows_of(this)[1:4]

        assert _after(red_s)["external_reference"] == "shopify:linen-tote/Red/S"
        assert _after(red_s)["variant_group"] == "shopify:linen-tote"
        assert _after(red_s)["name_el"] == "Linen Tote - Red, S"
        assert _after(red_s)["attributes"] == "Color: Red; Size: S"
        assert _after(red_s)["mpn"] == "WV-100"
        assert any(
            col == "mpn" and "not a valid GTIN" in msg
            for col, msg in told(red_s)
        )
        assert _after(red_s)["images"] == (
            "https://shop.example.com/cdn/tote-red.png | "
            "https://shop.example.com/cdn/tote-all.png | "
            "https://shop.example.com/cdn/tote-blue.png"
        )
        assert _after(blue_s)["images"].startswith(
            "https://shop.example.com/cdn/tote-blue.png |"
        )
        assert _after(red_m)["external_reference"] == "shopify:linen-tote/Red/M"

    def test_untaxed_draft_negative_stock_and_listed_notices(self, this):
        book = rows_of(this)[4]
        assert _after(book)["active"] == 0
        assert _after(book)["stock"] == 0
        assert _after(book)["vat"] == "0"
        assert any(col == "stock" for col, _msg in told(book))
        assert any(col == "vat" for col, _msg in told(book))

        notices = _said(this)
        assert "This is a product export of Shopify." in notices
        assert "Products with options that become variant groups: 1." in notices
        assert (
            'Prices per market are not taken over: "Price / greece" (1).'
            in notices
        )
        assert (
            "Metafields are not taken over: "
            '"Color (product.metafields.shopify.color-pattern)" (2).' in notices
        )
        assert '"Product category" (3)' in notices

    def test_same_file_twice_makes_zero_writes(self, owner, this):
        applied = apply_all(this, owner)
        assert (applied.created, applied.failed, applied.pictures_failed) == (
            5,
            0,
            0,
        )

        again = _answered(
            owner,
            (FIXTURES / "products_old.csv").read_bytes(),
            choices={"may_set_cost": True},
        )

        assert (again.to_create, again.to_update, again.unchanged) == (0, 0, 5)


def test_three_options_and_twelve_variants(owner):
    keys = [
        "URL handle",
        "Title",
        "Option1 name",
        "Option1 value",
        "Option2 name",
        "Option2 value",
        "Option3 name",
        "Option3 value",
        "SKU",
        "Price",
        "Charge tax",
    ]
    rows: list[list[str]] = []
    idx = 0
    for color in ("Black", "White"):
        for size in ("S", "M", "L"):
            for fit in ("Regular", "Slim"):
                idx += 1
                rows.append(
                    [
                        "oxford-shirt",
                        "Oxford Shirt" if idx == 1 else "",
                        "Color" if idx == 1 else "",
                        color,
                        "Size" if idx == 1 else "",
                        size,
                        "Fit" if idx == 1 else "",
                        fit,
                        f"OX-{idx:02d}",
                        "49.00",
                        "true",
                    ]
                )
    content = csv_file(keys, *rows, separator=",")

    this = _answered(owner, content)
    applied = apply_all(this, owner)

    assert (applied.created, applied.failed) == (12, 0)
    products = list(Product.objects.order_by("sku"))
    assert len(products) == 12
    assert len({p.variant_group_id for p in products}) == 1
    assert (
        products[0].external_reference == "shopify:oxford-shirt/Black/S/Regular"
    )


def test_duplicate_sku_across_two_variants_is_an_error(owner):
    content = _of_shopify(
        {
            "URL handle": "scarf",
            "Title": "Wool Scarf",
            "Option1 name": "Color",
            "Option1 value": "Red",
            "SKU": "DUP-SKU",
        },
        {
            "URL handle": "scarf",
            "Title": "",
            "Option1 name": "",
            "Option1 value": "Blue",
            "SKU": "DUP-SKU",
        },
    )

    this = _answered(owner, content)

    assert this.with_errors == 2
    assert all(row.action == "ERROR" for row in rows_of(this))


def test_cost_per_item_requires_owner_to_apply(tenant, owner):
    content = _of_shopify({"SKU": "COST-1", "Cost per item": "4.50"})
    this = _answered(owner, content, choices={"may_set_cost": True})
    admin = store_staff(tenant, role=TenantMembershipRole.ADMIN)

    with pytest.raises(imports.NotNow):
        imports.start_applying(
            this.job_id, admin, skip_errors=False, may_set_cost=False
        )

    applied = apply_all(this, owner)
    assert applied.created == 1
    assert str(Product.objects.get(sku="COST-1").cost_price.amount) == "4.50"


def test_prices_without_vat_and_discount_rounding_warning(owner):
    content = _of_shopify(
        {"SKU": "NET-1", "Price": "999.99", "Compare-at price": "1240"}
    )

    this = _answered(owner, content, prices_with_vat=False)
    [row] = rows_of(this)

    assert _after(row)["price"] == "1240"
    assert _after(row)["discount_percent"] == "19.36"
    assert any(
        col == "discount_percent" and "shoppers will see" in msg
        for col, msg in told(row)
    )
