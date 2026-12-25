"""The export of a WooCommerce shop (the cases W1 to W17 of django#1254)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.files.storage import default_storage
from django.utils import timezone
from openpyxl import load_workbook

from core.net.safe_fetch import (
    FetchBusyError,
    FetchStatusError,
    FetchTemporaryError,
)
from product.catalogue import fetching, imports, pauses, purging
from product.catalogue.imports import NotNow
from product.factories.product import ProductFactory
from product.models import (
    CatalogueImport,
    CatalogueImportRow,
    CatalogueJob,
    Product,
)
from tests.integration.product.catalogue.shops import (
    ANSWERS,
    answered,
    asked,
    exported,
    of_woocommerce,
    rates,
    table_of,
)
from tests.integration.product.catalogue.sites import A, B, C, of, picture
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    rows_of,
    told,
    undone,
    uploaded,
)

pytestmark = pytest.mark.usefixtures("media")


@pytest.fixture(autouse=True)
def _rates():
    rates()


def after(row: CatalogueImportRow) -> dict[str, Any]:
    """Column to what the row makes of it."""
    return {key: change[1] for key, change in row.changes.items()}


def one(owner, *rows: dict[str, str], **answers: Any) -> CatalogueImportRow:
    """The only row that a file of *rows* leaves."""
    [row] = rows_of(answered(owner, of_woocommerce(*rows), **answers))
    return row


def warned(row: CatalogueImportRow, column: str) -> list[str]:
    assert not any(each["blocks"] for each in row.problems), row.problems
    return [text for where, text in told(row) if where == column]


def said(this: CatalogueImport) -> str:
    return "\n".join(notice["text"] for notice in this.notices)


PARENT = {"ID": "1", "Type": "variable", "Name": "Tee", "Regular price": ""}
CHILD = {"Type": "variation", "Parent": "id:1", "Name": "Tee - S"}


class TestARealFile:
    @pytest.fixture
    def this(self, owner, sites) -> CatalogueImport:
        addresses = {
            url
            for row in table_of(exported("el"))
            for url in row["Εικόνες"].split(", ")
            if url
        }
        sites.there = {
            url: picture(size=10 + place)
            for place, url in enumerate(sorted(addresses))
        }
        return answered(owner, exported("el"))

    def test_what_becomes_of_each_row(self, this):
        assert [
            (row.number, row.code, row.action) for row in rows_of(this)
        ] == [
            (2, "0012-A", "CREATE"),
            (4, "BLOUZA-R-S", "CREATE"),
            (5, "woo:60", "CREATE"),
            (6, "woo:61", "CREATE"),
            (8, "woo:63", "CREATE"),
            (9, "woo:64", "CREATE"),
            (10, "KENO", "LEFT_OUT"),
            (11, "PIATO", "CREATE"),
            (12, "KANATA", "CREATE"),
            (13, "=POT", "CREATE"),
            (14, "SET", "LEFT_OUT"),
            (15, "EXT", "LEFT_OUT"),
            (16, "SEMINAR", "LEFT_OUT"),
            (17, "PDF", "LEFT_OUT"),
        ]
        assert (this.to_create, this.left_out, this.with_errors) == (9, 5, 0)

    def test_both_languages_give_the_same_rows(self, owner, this):
        def seen(of_import: CatalogueImport) -> list[Any]:
            return [
                (row.number, row.code, row.action, row.changes, row.problems)
                for row in rows_of(of_import)
            ]

        other = answered(owner, exported("en"))

        assert seen(this) == seen(other)
        assert '"Meta: supplier_note" (1)' in said(other)

    def test_a_product_with_all_it_can_have(self, this):
        row = rows_of(this)[0]

        assert after(row) == {
            "sku": "0012-A",
            "external_reference": "woo:54",
            "name_el": "Κούπα «Πρωινό» & καφές",
            "description_el": (
                "<p>Χειροποίητη κούπα 300 ml.</p>\n"
                "<p>- Αντέχει στο πλυντήριο<br>και στα μικροκύματα.</p>\n"
                "<ul>\n<li>Πηλός</li>\n<li>Διαδρομή C:\\nea</li>\n</ul>\n"
                "<p>Διαστάσεις [8 x 10 cm].</p>"
            ),
            "price": "20",
            "discount_percent": "25",
            "vat": "24",
            "stock": 14,
            "low_stock_threshold": 3,
            "active": 0,
            "category": "Σπίτι > Κουζίνα",
            "brand": "Πηλός & Σία",
            "attributes": "Υλικό: Πηλός | Γυαλί, ματ",
            "tags": "πηλός | χειροποίητο, τοπικό",
            "images": (
                "https://shop.example.com/wp-content/uploads/2026/12/"
                "koupa.png | https://shop.example.com/wp-content/uploads/"
                "2026/12/koupa-piso.png"
            ),
            "weight_kg": "0.35",
            "length_cm": "12",
            "width_cm": "8",
            "height_cm": "10",
        }
        assert row.with_vat == [None, "24.8"]
        [why] = warned(row, "gtin")
        assert why.startswith("5201234567893 is not taken over: ")

    def test_a_variation_has_its_own_and_what_all_share(self, this):
        red, blue = rows_of(this)[1:3]

        assert after(red) == {
            "sku": "BLOUZA-R-S",
            "external_reference": "woo:59",
            "name_el": "Μπλούζα - Κόκκινο, S",
            "description_el": "<p>Η κόκκινη.</p>",
            # Its tax class is that of its product.
            "price": "26.55",
            "vat": "13",
            "stock": 4,
            "active": 0,
            "category": "Ρούχα",
            "brand": "Υφαντά",
            # The fabric is on the product alone.
            "attributes": "Χρώμα: Κόκκινο; Μέγεθος: S; Ύφασμα: Βαμβάκι",
            "variant_group": "woo:57",
            "discount_percent": "0",
            "images": (
                "https://shop.example.com/wp-content/uploads/2026/12/"
                "blouza-kokkini.png"
            ),
            "weight_kg": "0.18",
        }
        shared = after(blue)
        assert shared["description_el"] == "<p>Μπλούζα από βαμβάκι.</p>"
        assert (shared["vat"], shared["weight_kg"]) == ("24", "0.2")
        assert shared["images"].count("|") == 1

    def test_what_is_said_of_the_file(self, this):
        assert said(this).split("\n")[:3] == [
            "This is a product export of WooCommerce.",
            (
                "Variable products that become variant groups: 3. Each of "
                "their variations is a product."
            ),
            (
                "Your store has no place for this, so it is not taken over: "
                '"Είναι προτεινόμενο;" (1), '
                '"Να επιτρέπονται λίστες αναμονής;" (1), '
                '"Μεμονωμένη πώληση;" (1), "Σημείωση αγοράς" (1), '
                '"Αύξηση πωλήσεων" (1).'
            ),
        ]

    def test_applied_and_uploaded_again_it_changes_nothing(
        self, owner, this, sites
    ):
        this = apply_all(this, owner)
        assert (this.created, this.failed, this.pictures_failed) == (9, 0, 0)

        again = answered(owner, exported("en"))

        assert (again.to_create, again.to_update, again.with_errors) == (
            0,
            0,
            0,
        ), [(row.code, row.changes) for row in rows_of(again) if row.changes]
        assert (again.unchanged, again.left_out) == (9, 5)
        assert not again.names.exists()

    def test_the_variations_are_one_group(self, owner, this):
        apply_all(this, owner)

        red = Product.objects.get(sku="BLOUZA-R-S")
        assert red.variant_group is not None
        assert red.variant_group.translations.get().name == "Μπλούζα"
        assert red.variant_group.variants.count() == 3
        assert {
            each.attribute_value.attribute.translations.get().name: (
                each.attribute_value.attribute.is_variant
            )
            for each in red.product_attributes.all()
        } == {"Χρώμα": True, "Μέγεθος": True, "Ύφασμα": False}

    def test_the_pictures_that_variations_share_are_fetched_once(
        self, owner, this, sites
    ):
        apply_all(this, owner)

        shared = [url for url in sites.asked if url.endswith("blouza.png")]
        assert len(shared) == 1
        blue, any_size = (
            Product.objects.get(external_reference=f"woo:{number}")
            for number in (60, 61)
        )
        assert of(blue) == of(any_size)
        assert [each.image.name for each in blue.images.order_by("pk")] == [
            each.image.name for each in any_size.images.order_by("pk")
        ]

    def test_an_undo_takes_it_all_back(self, owner, this):
        this = apply_all(this, owner)

        undone(this, owner)

        assert not Product.objects.exists()

    def test_no_row_has_a_column_too_many(self, this):
        assert len(table_of(exported("el"))) == this.rows_total + 2


class TestTheQuestions:
    def test_nothing_is_read_before_they_have_answers(self, owner):
        this = asked(owner, exported("el"))

        assert this.source == "WOOCOMMERCE"
        assert this.questions == {
            "taxes": [["class:", 6], ["class:reduced-rate", 2], ["untaxed", 1]],
            # It has a column with brands.
            "attributes": [],
        }
        assert (this.rows_total, this.is_busy) == (0, False)
        assert not this.rows.exists()

    def test_which_attribute_is_the_brand(self, owner):
        content = of_woocommerce(
            {
                "Attribute 1 name": "Μάρκα",
                "Attribute 1 value(s)": "Bosch",
                "Attribute 2 name": "Χρώμα",
                "Attribute 2 value(s)": "Μπλε",
            }
        )
        this = asked(owner, content)
        assert this.questions["attributes"] == ["Μάρκα", "Χρώμα"]
        imports.answer(
            this.job_id,
            ANSWERS | {"brand_attribute": "Μάρκα"},
            create_structure=True,
        )
        imports.check(this.job_id)

        [row] = rows_of(this)
        assert after(row)["brand"] == "Bosch"
        assert after(row)["attributes"] == "Χρώμα: Μπλε"

    @pytest.mark.parametrize(
        ("with_vat", "price", "gross"),
        [(True, "8.06", "9.99"), (False, "10", "12.4")],
    )
    def test_prices_with_or_without_vat(self, owner, with_vat, price, gross):
        row = one(owner, {}, prices_with_vat=with_vat)

        assert after(row)["price"] == price
        assert row.with_vat == [None, gross]

    def test_the_language_of_the_texts(self, owner):
        ProductFactory(sku="P", mpn="")

        row = one(owner, {"SKU": "P", "Name": "Cup"}, language="en")

        assert after(row)["name_en"] == "Cup"
        assert "name_el" not in row.changes

    def test_a_file_without_tax_classes_asks_for_all_at_once(self, owner):
        this = asked(owner, of_woocommerce({}, {}))

        assert this.questions["taxes"] == [["unknown", 2]]

    def test_answers_are_taken_once(self, owner):
        this = asked(owner, of_woocommerce({}))
        imports.answer(this.job_id, ANSWERS, create_structure=True)

        with pytest.raises(NotNow, match="does not wait for answers"):
            imports.answer(this.job_id, ANSWERS, create_structure=True)

        assert CatalogueJob.objects.get(pk=this.job_id).status == "PENDING"

    def test_it_holds_up_no_other_import(self, owner):
        this = asked(owner, of_woocommerce({}))
        answered(owner, of_woocommerce({"Name": "other"}))
        CatalogueImport.objects.exclude(pk=this.pk).update(is_busy=True)

        with pytest.raises(NotNow, match="Another import"):
            imports.answer(this.job_id, ANSWERS, create_structure=True)

        this.refresh_from_db()
        assert this.answers is None

    def test_after_its_week_it_is_gone(self, owner):
        this = asked(owner, of_woocommerce({}))
        CatalogueJob.objects.update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )

        assert purging.purge() == {"purged": 1, "stranded": 0}

        assert CatalogueJob.objects.get().status == "EXPIRED"
        with pytest.raises(NotNow, match="does not wait for answers"):
            imports.answer(this.job_id, ANSWERS, create_structure=True)

    def test_a_file_of_a_supplier_is_read_as_before(self, owner):
        ProductFactory(sku="mug", mpn="", stock=1)

        this = uploaded(
            owner,
            csv_file(["sku", "type", "name", "stock"], ["mug", "x", "y", 5]),
        )

        assert (this.source, this.questions) == ("", None)
        [row] = rows_of(this)
        assert after(row) == {"stock": 5}


class TestVariations:
    def test_before_their_product_in_the_file(self, owner):
        shared = {"Categories": "Ρούχα", "Description": "Κείμενο"}

        row = one(owner, CHILD, PARENT | shared)

        assert after(row)["category"] == "Ρούχα"
        assert after(row)["description_el"] == "<p>Κείμενο</p>"
        assert after(row)["variant_group"] == "woo:1"
        assert warned(row, "variant_group") == []

    def test_without_their_product(self, owner):
        row = one(owner, CHILD)

        assert after(row)["variant_group"] == "id:1"
        [why] = warned(row, "variant_group")
        assert why.startswith("Its variable product is not in the file")

    def test_a_product_named_by_its_code(self, owner):
        row = one(owner, PARENT | {"SKU": "TEE"}, CHILD | {"Parent": "TEE"})

        assert after(row)["variant_group"] == "woo:1"

    def test_one_without_a_name(self, owner):
        row = one(
            owner,
            PARENT,
            CHILD
            | {
                "Name": "",
                "Attribute 1 name": "Size",
                "Attribute 1 value(s)": "M",
            },
        )

        assert after(row)["name_el"] == "Tee - M"

    def test_of_any_size(self, owner):
        row = one(
            owner,
            PARENT,
            CHILD | {"Attribute 1 name": "Size", "Attribute 1 value(s)": ""},
        )

        [why] = warned(row, "attributes")
        assert why.startswith('In WooCommerce the shopper chooses "Size"')
        assert "attributes" not in row.changes

    def test_a_hidden_product_hides_them(self, owner):
        content = of_woocommerce(PARENT | {"Published": "-1"}, CHILD)

        [row] = rows_of(answered(owner, content, choices={"publish_new": True}))

        assert after(row)["active"] == 0

    @pytest.mark.parametrize("cell", ["", "parent"])
    def test_a_stock_they_share(self, owner, cell):
        row = one(owner, PARENT | {"Stock": "10"}, CHILD | {"Stock": cell})

        assert after(row)["stock"] == 10
        [why] = warned(row, "stock")
        assert why.startswith("WooCommerce counts 10 for all the variations")

    @pytest.mark.parametrize(
        ("of_product", "own", "cost"),
        [("5", "", "5"), ("", "2", "2"), ("5", "2", None)],
    )
    def test_what_they_cost(self, owner, of_product, own, cost):
        content = of_woocommerce(
            PARENT | {"Cost of goods": of_product},
            CHILD | {"Cost of goods": own},
        )

        [row] = rows_of(
            answered(owner, content, choices={"may_set_cost": True})
        )

        assert after(row).get("cost_price") == cost
        assert len(warned(row, "cost_price")) == (cost is None)


class TestWhatIsNoProductHere:
    @pytest.mark.parametrize(
        ("row", "why"),
        [
            ({"Type": "grouped"}, "It only groups other products"),
            ({"Type": "external"}, "It is sold on another site."),
            ({"Type": "simple, virtual"}, "It is a service"),
            ({"Type": "variation, downloadable, virtual"}, "It is a file"),
            (
                {"Type": "subscription"},
                'Your store has no products of the type "subscription".',
            ),
            (PARENT, "None of its variations is in the file"),
        ],
    )
    def test_it_is_said_and_stops_nothing(self, owner, row, why):
        this = answered(owner, of_woocommerce(row, {"SKU": "ok"}))

        left, taken = rows_of(this)
        assert (left.action, taken.action) == ("LEFT_OUT", "CREATE")
        [(_column, text)] = told(left)
        assert text.startswith(why)
        assert (this.left_out, this.with_errors, this.with_warnings) == (
            1,
            0,
            1,
        )
        apply_all(this, owner)
        assert [each.sku for each in Product.objects.all()] == ["ok"]

    @pytest.mark.parametrize(
        ("cells", "code"),
        [
            ({"SKU": "S"}, "S"),
            ({}, "woo:100"),
            ({"ID": ""}, "P0"),
            ({"ID": "", "Name": ""}, "grouped"),
        ],
    )
    def test_what_it_is_called(self, owner, cells, code):
        this = answered(
            owner, of_woocommerce({"Type": "grouped"} | cells, {"SKU": "ok"})
        )

        assert rows_of(this)[0].code == code

    @pytest.mark.parametrize(
        ("type_of", "why"),
        [
            (
                "variation, virtual",
                (
                    "None of its variations can be imported. Each has its reason "
                    "in its row."
                ),
            ),
            (
                "simple",
                (
                    "None of its variations is in the file, and they are what is "
                    "sold."
                ),
            ),
        ],
    )
    def test_a_product_none_of_whose_variations_is_one(
        self, owner, type_of, why
    ):
        first, *_others = rows_of(
            answered(owner, of_woocommerce(PARENT, CHILD | {"Type": type_of}))
        )

        assert told(first) == [("", why)]


def _day(days: int) -> str:
    return f"{timezone.localtime() + timedelta(days=days):%Y-%m-%d %H:%M:%S}"


class TestSales:
    @pytest.mark.parametrize(
        ("dates", "percent", "said_of_it"),
        [
            ((None, None), "20", ""),
            ((-5, None), "20", ""),
            ((-5, 5), "20", "The sale ends on"),
            ((-5, -1), "0", ""),
            ((2, 5), "0", "The sale price is not taken over: it starts on"),
        ],
    )
    def test_a_discount_while_it_is_on(self, owner, dates, percent, said_of_it):
        starts, ends = ("" if day is None else _day(day) for day in dates)

        row = one(
            owner,
            {
                "Regular price": "12,40",
                "Sale price": "9,92",
                "Date sale price starts": starts,
                "Date sale price ends": ends,
            },
        )

        assert after(row)["discount_percent"] == percent
        warnings = [
            why
            for why in warned(row, "discount_percent")
            if "no earlier price" not in why
        ]
        assert len(warnings) == bool(said_of_it)
        assert all(why.startswith(said_of_it) for why in warnings)

    def test_a_date_nobody_can_read(self, owner):
        row = one(
            owner, {"Sale price": "5", "Date sale price ends": "1/2/2027"}
        )

        assert after(row)["discount_percent"] == "0"
        [why] = warned(row, "discount_percent")
        assert why.endswith("its date 1/2/2027 cannot be read.")

    def test_a_price_that_no_percentage_gives(self, owner):
        row = one(owner, {"Regular price": "1240", "Sale price": "999.99"})

        assert after(row)["discount_percent"] == "19.36"
        why, _no_earlier = warned(row, "discount_percent")
        assert why == (
            "The sale price with VAT was 999.99. With a discount of 19.36% "
            "shoppers will see 999.94."
        )

    def test_a_product_that_is_given_away(self, owner):
        row = one(owner, {"Regular price": "10", "Sale price": "0"})

        assert after(row)["discount_percent"] == "100"
        assert warned(row, "discount_percent")[0] == (
            "The sale price is 0, so shoppers get the product for free."
        )

    def test_a_sale_that_is_over_ends_here_too(self, owner):
        ProductFactory(sku="P", mpn="", price=10, discount_percent=20)

        row = one(owner, {"SKU": "P", "Sale price": ""})

        assert row.changes["discount_percent"] == ["20", "0"]


class TestStock:
    def test_one_that_is_not_counted_is_left_alone(self, owner):
        ProductFactory(sku="P", mpn="", stock=7)

        there, new = rows_of(
            answered(
                owner,
                of_woocommerce(
                    {"SKU": "P", "Stock": "", "In stock?": "1"},
                    {"SKU": "N", "Stock": "", "In stock?": "1"},
                ),
            )
        )

        assert "stock" not in there.changes
        assert "stock" not in new.changes
        [why] = warned(new, "stock")
        assert why.startswith("WooCommerce does not count the stock")

    def test_one_that_is_out_and_not_counted_needs_no_word(self, owner):
        row = one(owner, {"Stock": "", "In stock?": "0"})

        assert warned(row, "stock") == []

    @pytest.mark.parametrize(("here", "said_of_it"), [(7, 1), (0, 0)])
    def test_one_that_is_out_there_and_not_here(self, owner, here, said_of_it):
        ProductFactory(sku="P", mpn="", stock=here)

        row = one(owner, {"SKU": "P", "Stock": "", "In stock?": "0"})

        assert "stock" not in row.changes
        assert (
            warned(row, "stock")
            == [
                (
                    "It is out of stock in the file, which does not count it. Here it "
                    "stays at 7 and on sale."
                )
            ][:said_of_it]
        )

    def test_below_zero(self, owner):
        ProductFactory(sku="P", mpn="", stock=7)

        row = one(owner, {"SKU": "P", "Stock": "-2"})

        assert row.changes["stock"] == [7, 0]
        assert warned(row, "stock")[0] == (
            "WooCommerce has -2. The stock here becomes 0."
        )


class TestWhatDoesNotFit:
    def test_several_categories_and_brands(self, owner):
        row = one(
            owner,
            {
                "Categories": "A, B > C, B, D > E",
                "Brands": "X > Y, X, Z",
            },
        )

        assert (after(row)["category"], after(row)["brand"]) == ("B > C", "Y")
        assert warned(row, "category") == [
            'A product is in one category here. Left out: "A", "D > E".'
        ]
        assert warned(row, "brand") == [
            'A product has one brand here. Left out: "Z".'
        ]

    def test_a_text_with_what_only_wordpress_shows(self, owner):
        row = one(
            owner,
            {
                "Description": (
                    '[gallery ids="1"]a<script>x()</script>'
                    '<img src="https://old.example/1.png">'
                )
            },
        )

        assert after(row)["description_el"] == (
            '<p>a<img src="https://old.example/1.png"></p>'
        )
        assert warned(row, "description_el") == [
            (
                "These parts of the text are made by WordPress and are left "
                "out: [gallery]."
            ),
            "This cannot be published and is left out: <script>.",
            (
                "The pictures in the text stay on old.example, so they are "
                "gone when that site closes."
            ),
        ]

    def test_more_pictures_than_a_product_takes(self, owner, settings):
        settings.CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW = 1

        row = one(owner, {"Images": f"{A}, {A}, {B}"})

        assert after(row)["images"] == A
        assert warned(row, "images")[0] == (
            "It has 2 pictures. The first 1 are taken."
        )

    def test_a_code_that_is_no_gtin(self, owner):
        row = one(owner, {"GTIN, UPC, EAN, or ISBN": "123"})

        assert "gtin" not in row.changes
        assert warned(row, "gtin")[0].startswith("123 is not taken over: ")

    def test_one_that_is(self, owner):
        row = one(owner, {"GTIN, UPC, EAN, or ISBN": "5201234567894"})

        assert after(row)["gtin"] == "5201234567894"

    def test_a_product_hidden_from_the_lists(self, owner):
        row = one(owner, {"Visibility in catalog": "hidden"})

        [why] = warned(row, "active")
        assert why.startswith("WooCommerce does not show it in all its lists")


class TestAProductThatIsThere:
    def test_it_keeps_its_link_to_another_system(self, owner):
        ProductFactory(sku="P", mpn="", external_reference="erp-7")

        row = one(owner, {"SKU": "P"})

        assert "external_reference" not in row.changes
        assert warned(row, "external_reference") == [
            "The product has erp-7 here, and keeps it."
        ]

    def test_it_gets_one_when_it_has_none(self, owner):
        ProductFactory(sku="P", mpn="", external_reference=None)

        row = one(owner, {"SKU": "P", "ID": "9"})

        assert after(row)["external_reference"] == "woo:9"

    @pytest.mark.parametrize("active", [True, False])
    def test_a_published_one_stays_as_it_is_here(self, owner, active):
        ProductFactory(sku="P", mpn="", active=active)

        row = one(owner, {"SKU": "P", "Published": "1"})

        assert "active" not in row.changes


def test_the_rows_with_errors_come_back_in_our_columns(owner):
    """So that a variation needs its product no more."""
    this = answered(
        owner,
        of_woocommerce(
            PARENT | {"Categories": "Ρούχα"}, CHILD | {"Regular price": ""}
        ),
    )
    assert this.with_errors == 1

    sheet = load_workbook(this.report.open("rb"))["Products"]
    heading, row = sheet.iter_rows(values_only=True)
    found = dict(zip(heading, row, strict=True))
    assert found["category"] == "Ρούχα"
    assert found["external_reference"] == "woo:101"
    assert "price" in found["problem"]

    found = {key: found[key] for key in found if key != "problem"}
    found["price_gross"] = Decimal(10)
    again = uploaded(
        owner,
        csv_file(list(found), [value for value in found.values()]),
        create_structure=True,
    )
    assert (again.source, again.to_create, again.with_errors) == ("", 1, 0)


def _shirts(count: int, images: str) -> bytes:
    return of_woocommerce(
        PARENT | {"Images": images},
        *(CHILD | {"Name": f"Tee - {number}"} for number in range(count)),
    )


def test_what_is_fetched_once_counts_once(owner, sites, settings):
    settings.CATALOGUE_IMPORT_MAX_PICTURES = 2

    this = answered(owner, _shirts(5, f"{A}, {B}"))

    assert (this.job.status, this.to_create) == ("REVIEW", 5)
    assert "Pictures are fetched from: img.example.com (2)." in said(this)

    over = answered(owner, _shirts(5, f"{A}, {B}, {C}"))
    assert over.refusal == (
        "The file has more than 2 new pictures. Import it in parts."
    )


@pytest.mark.parametrize(
    ("found", "asked_for"),
    [
        (FetchStatusError(404, "x"), 1),
        (b"no picture", 1),
        (FetchTemporaryError("x"), fetching.MAX_TRIES),
        (FetchBusyError("x"), fetching.MAX_BUSY),
    ],
)
def test_a_shared_picture_that_fails_is_asked_for_as_one(
    owner, sites, monkeypatch, found, asked_for
):
    monkeypatch.setattr(pauses, "PAUSES", (timedelta(0),) * 4)
    sites.there[A] = found

    this = apply_all(answered(owner, _shirts(6, f"{A}, {B}")), owner)

    assert sites.asked.count(A) == asked_for
    assert (this.pictures_failed, this.pictures_added) == (6, 6)
    [why] = set(
        this.pictures.filter(state="FAILED").values_list("why", flat=True)
    )
    assert why


def test_a_failure_of_one_product_is_not_the_others(owner, sites, monkeypatch):
    real, failed = fetching._store, []

    def fails_once(*args):
        if not failed:
            failed.append(1)
            raise IndexError
        return real(*args)

    monkeypatch.setattr(fetching, "_store", fails_once)

    this = apply_all(answered(owner, _shirts(3, A)), owner)

    assert (this.pictures_failed, this.pictures_added) == (1, 2)


def test_the_files_of_shared_pictures_are_there(owner, sites):
    sites.there = {A: picture()}
    this = answered(
        owner,
        of_woocommerce(
            PARENT | {"Images": A}, CHILD, CHILD | {"Name": "Tee - M"}
        ),
    )

    apply_all(this, owner)

    first, second = Product.objects.order_by("pk")
    assert sites.asked == [A]
    assert of(first) == of(second) == [(A, True)]
    [name] = {each.images.get().image.name for each in (first, second)}
    assert default_storage.exists(name)
