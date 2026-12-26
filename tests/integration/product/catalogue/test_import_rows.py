"""What one row would change, and every way it can be wrong (cases B)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.utils import timezone
from djmoney.money import Money
from measurement.measures import Distance, Weight

from order.models.stock_reservation import StockReservation
from product.factories.product import ProductFactory
from product.models import Product, ProductPriceSpell
from tests.integration.product.catalogue.uploads import (
    csv_file,
    problems,
    rows_of,
    uploaded,
    xlsx_file,
)
from vat.models import Vat


@pytest.fixture
def mug() -> Product:
    vat, _created = Vat.objects.get_or_create(value=Decimal("24.0"))
    product = ProductFactory(
        sku="mug",
        external_reference="woo:7",
        slug="mug",
        price=Money(Decimal("10.00"), "EUR"),
        cost_price=Money(Decimal("4.00"), "EUR"),
        discount_percent=Decimal(0),
        vat=vat,
        stock=8,
        low_stock_threshold=2,
        active=True,
        gtin="",
        mpn="M-1",
        has_no_identifiers=False,
        weight=Weight(kg=1),
        length=Distance(cm=7),
        translations=[],
    )
    product.translations.all().delete()
    product = Product.objects.get(pk=product.pk)
    product.set_current_language("el")
    product.name = "Κούπα"
    product.description = "<p>Ζεστή</p>"
    product.save()
    # Sold at this price for long enough to stand beside a reduction.
    ProductPriceSpell.objects.filter(product=product).update(
        valid_from=timezone.now() - timedelta(days=60)
    )
    return product


def row(owner, *, may_set_cost: bool = True, **cells: Any):
    """The one row of a file with these cells, for the mug by default."""
    cells = {"sku": "mug", **cells}
    content = xlsx_file(list(cells), list(cells.values()))
    [found] = rows_of(uploaded(owner, content, may_set_cost=may_set_cost))
    return found


def text_of(found) -> str:
    [problem] = found.problems
    return problem["text"]


@pytest.mark.parametrize(
    ("column", "cell", "change"),
    [
        ("external_reference", "woo:8", ["woo:7", "woo:8"]),
        ("external_reference", "#CLEAR", ["woo:7", None]),
        ("slug", "cup", ["mug", "cup"]),
        ("price", 12.5, ["10", "12.5"]),
        ("price", "12,50", ["10", "12.5"]),
        ("price", "12.50", ["10", "12.5"]),
        ("price", 36.300000000000004, ["10", "36.3"]),
        ("discount_percent", 15, ["0", "15"]),
        ("cost_price", 3, ["4", "3"]),
        ("cost_price", "#CLEAR", ["4", None]),
        ("stock", 5, [8, 5]),
        ("low_stock_threshold", "0", [2, 0]),
        ("active", 0, [1, 0]),
        ("active", False, [1, 0]),
        ("gtin", "4006381333931", [None, "4006381333931"]),
        ("gtin", 4006381333931, [None, "4006381333931"]),
        ("mpn", "#CLEAR", ["M-1", None]),
        ("weight_kg", "0,25", ["1", "0.25"]),
        ("length_cm", 7.5, ["7", "7.5"]),
        ("length_cm", "#CLEAR", ["7", None]),
        ("name_el", "Ποτήρι", ["Κούπα", "Ποτήρι"]),
        ("name_en", "Mug", [None, "Mug"]),
        ("description_el", "<p>Κρύα</p>", ["<p>Ζεστή</p>", "<p>Κρύα</p>"]),
        ("description_el", " #CLEAR ", ["<p>Ζεστή</p>", None]),
        ("description_el", "#clear", ["<p>Ζεστή</p>", None]),
        ("mpn", "2E10", ["M-1", "2E10"]),
        ("seo_title_el", "Κούπα", [None, "Κούπα"]),
    ],
)
def test_a_change(owner, mug, column, cell, change):
    found = row(owner, **{column: cell})

    assert (found.action, found.problems) == ("UPDATE", [])
    assert found.changes == {column: change}


@pytest.mark.parametrize("unit", ["m2", "M2", " m² "])
def test_a_unit_is_read_however_it_is_typed(owner, mug, unit):
    found = row(owner, net_quantity="8,25", net_quantity_unit=unit)

    assert (found.action, found.problems) == ("UPDATE", [])
    assert found.changes == {
        "net_quantity": [None, "8.25"],
        "net_quantity_unit": [None, "m2"],
    }


@pytest.mark.parametrize(
    ("cells", "column", "why"),
    [
        ({"net_quantity": 750}, "net_quantity_unit", "Choose the unit"),
        ({"net_quantity_unit": "ml"}, "net_quantity", "Fill in how much"),
        (
            {"net_quantity": 750, "net_quantity_unit": "κιλό"},
            "net_quantity_unit",
            "Write g for grams, kg for kilograms",
        ),
        (
            {"net_quantity": 0, "net_quantity_unit": "ml"},
            "net_quantity",
            "Write a quantity above zero.",
        ),
    ],
)
def test_a_quantity_that_gives_no_price_per_unit(
    owner, mug, cells, column, why
):
    found = row(owner, **cells)

    [problem] = found.problems
    assert (found.action, problem["column"]) == ("ERROR", column)
    assert why in problem["text"]


@pytest.mark.parametrize("cell", [None, "", "  "])
def test_an_empty_cell_changes_nothing(owner, mug, cell):
    found = row(owner, price=cell, name_el=cell, stock=cell, active=cell)

    assert (found.action, found.changes, found.problems) == (
        "UNCHANGED",
        {},
        [],
    )


@pytest.mark.parametrize(
    ("column", "cell", "why"),
    [
        ("price", "abc", "This is not a number."),
        ("price", "1.234,50", "Write the number with one mark"),
        ("price", "1.250", "Write it without a mark for thousands"),
        ("price", "12_50", "This is not a number."),
        ("price", "1,2E+03", "The spreadsheet shortened this number"),
        ("price", -1, "Write a number from 0 up."),
        ("price", 10**9, "This number is too large."),
        ("price", 1e40, "This number is too large."),
        ("weight_kg", 1e30, "This number is too large."),
        ("mpn", 1234567890123456789, "This number is too large."),
        ("price", "#CLEAR", "This cannot be emptied."),
        ("price", date(2026, 5, 12), "The spreadsheet turned this into a date"),
        ("price", "#N/A", "The cell shows a spreadsheet error"),
        ("price", "#ΤΙΜΗ!", "The cell shows a spreadsheet error"),
        ("price_gross", "#CLEAR", "This cannot be emptied."),
        ("vat", 99, "Your store has no such VAT rate."),
        ("discount_percent", 101, "Discount percent must be between"),
        ("discount_percent", -5, "Write a number from 0 up."),
        ("discount_percent", 12.345, "Ensure that there are no more than 2"),
        ("cost_price", -1, "Write a number from 0 up."),
        ("stock", "2.000", "Write it without a mark for thousands: 2.000"),
        ("low_stock_threshold", "1,000", "Write it without a mark"),
        ("stock", 2.5, "Write a whole number."),
        ("stock", -1, "Write a number from 0 up."),
        ("stock", 10**10, "Ensure this value is less than or equal"),
        ("stock", "#CLEAR", "This cannot be emptied."),
        ("active", 2, "Write 1 for yes or 0 for no."),
        ("active", "ναι", "This is not a number."),
        ("gtin", "4006381333930", "The last digit of this GTIN"),
        ("gtin", "5,20123E+12", "The spreadsheet shortened this code."),
        ("mpn", "x" * 71, "Ensure this value has at most 70 characters"),
        ("no_identifiers", 1, "Clear the GTIN and MPN before"),
        ("weight_kg", -1, "Write a number from 0 up."),
        ("slug", "με κενά εδώ", "Enter a valid"),
        ("name_el", "#CLEAR", "This cannot be emptied."),
        ("name_el", "x" * 256, "Ensure this value has at most 255"),
        ("name_el", "#Δ/Υ", "The cell shows a spreadsheet error"),
        ("description_el", "α" * 32_767, "The text is exactly as long as"),
        (
            "description_el",
            '<script>x</script><iframe src="https://evil.example"></iframe>',
            "This content contains markup",
        ),
    ],
)
def test_a_cell_that_cannot_be_imported(owner, mug, column, cell, why):
    found = row(owner, **{column: cell})

    assert found.action == "ERROR"
    assert problems(found)[0] == (column, "error")
    assert found.problems[0]["text"].startswith(why)


class TestWhichProduct:
    def test_by_its_reference_when_there_is_no_sku(self, owner, mug):
        found = row(owner, sku=None, external_reference="woo:7", price=5)

        assert (found.product_id, found.action) == (mug.pk, "UPDATE")

    def test_a_reference_nobody_has_is_given_to_the_product(self, owner, mug):
        found = row(owner, external_reference="new")

        assert found.changes == {"external_reference": ["woo:7", "new"]}

    @pytest.mark.parametrize(
        ("codes", "column", "why"),
        [
            ({"sku": None}, "", "The row has no SKU"),
            ({"sku": "nope"}, "sku", "No product has this code."),
            (
                {"sku": "123"},
                "sku",
                "A product has the code 00123: a spreadsheet may have",
            ),
            (
                {"sku": None, "external_reference": 77},
                "external_reference",
                "A product has the code 077: a spreadsheet may have",
            ),
            ({"sku": 5.2e12}, "sku", "No product has this code."),
            ({"sku": "5,2E+12"}, "sku", "The spreadsheet shortened"),
            ({"sku": "#CLEAR"}, "sku", "This cannot be emptied."),
            (
                {"sku": "nope", "external_reference": "woo:7"},
                "sku",
                "The product with this external reference has the SKU mug,",
            ),
            (
                {"external_reference": "woo:9"},
                "external_reference",
                "This is the external reference of another product",
            ),
            (
                {"sku": None, "external_reference": "nope"},
                "external_reference",
                "No product has this code.",
            ),
        ],
    )
    def test_codes_that_name_no_one_product(
        self, owner, mug, codes, column, why
    ):
        ProductFactory(sku="other", external_reference="woo:9")
        ProductFactory(sku="00123", external_reference="077")

        found = row(owner, **codes, price=5)

        assert (found.action, found.product_id) == ("ERROR", None)
        assert problems(found) == [(column, "error")]
        assert text_of(found).startswith(why)

    def test_a_deleted_product_stays_deleted(self, owner, mug):
        mug.delete()

        found = row(owner, price=5)

        assert (found.action, text_of(found)) == (
            "ERROR",
            "This product was deleted.",
        )

    def test_the_same_product_twice_is_an_error_of_both(self, owner, mug):
        ProductFactory(sku="cup")
        content = csv_file(
            ["sku", "external_reference", "price"],
            ["mug", "", 5],
            ["cup", "", 5],
            ["", "woo:7", 6],
        )

        found = rows_of(uploaded(owner, content))

        assert [each.action for each in found] == ["ERROR", "UPDATE", "ERROR"]
        assert (
            text_of(found[0])
            == text_of(found[2])
            == ("The same product is in rows 2, 4.")
        )

    def test_the_same_product_twice_in_two_chunks(
        self, owner, mug, monkeypatch
    ):
        monkeypatch.setattr("product.catalogue.imports.CHECK_CHUNK", 1)
        content = csv_file(["sku", "price"], ["mug", 5], ["mug", 6])

        found = rows_of(uploaded(owner, content))

        assert [each.action for each in found] == ["ERROR", "ERROR"]


class TestOneOfAKind:
    def test_an_address_another_product_has(self, owner, mug):
        ProductFactory(slug="cup").delete()

        found = row(owner, slug="cup")

        assert problems(found) == [("slug", "error")]
        assert text_of(found) == "Another product has this already."

    def test_an_address_given_twice(self, owner, mug):
        ProductFactory(sku="cup")
        content = csv_file(["sku", "slug"], ["mug", "new"], ["cup", "new"])

        found = rows_of(uploaded(owner, content))

        assert [text_of(each) for each in found] == [
            "Rows 2, 3 have the same value here."
        ] * 2


class TestPrices:
    def test_a_price_with_vat_becomes_the_price(self, owner, mug):
        found = row(owner, price_gross=24.8)

        assert (found.changes, found.problems) == ({"price": ["10", "20"]}, [])

    def test_the_new_rate_of_the_row_counts(self, owner, mug):
        Vat.objects.get_or_create(value=Decimal("13.0"))

        found = row(owner, price_gross=22.6, vat=13)

        assert found.changes == {"price": ["10", "20"], "vat": ["24", "13"]}

    @pytest.mark.parametrize("cells", [{}, {"price": 20}])
    def test_a_price_with_vat_at_a_rate_the_store_does_not_have(
        self, owner, mug, cells
    ):
        """Minus a hundred per cent would divide by nothing, and one row is
        no reason to end the import."""
        ProductFactory(sku="cup", mpn="", num_images=0)
        content = xlsx_file(
            ["sku", "price_gross", "vat", "mpn", *cells],
            ["mug", 24.8, -100, None, *cells.values()],
            ["cup", None, None, "M"],
        )

        wrong, right = rows_of(uploaded(owner, content))

        assert wrong.action == "ERROR"
        assert text_of(wrong) == "Your store has no such VAT rate."
        assert problems(wrong) == [("vat", "error")]
        assert (right.action, right.changes) == ("UPDATE", {"mpn": [None, "M"]})

    def test_one_that_no_net_gives_back_says_so(self, owner, mug):
        # 8.06 gives 9.99 and 8.07 gives 10.01: nothing gives 10.00.
        found = row(owner, price_gross=10)

        assert found.changes == {"price": ["10", "8.06"]}
        assert problems(found) == [("price_gross", "warning")]
        assert text_of(found) == (
            "The price without VAT is kept to the cent, so shoppers will see "
            "9.99 and not 10.00."
        )

    @pytest.mark.parametrize(
        ("price", "gross", "change"),
        [
            # As exported, one of them edited.
            (20, 12.4, ["10", "20"]),
            (10, 24.8, ["10", "20"]),
            # Both, and they agree.
            (20, 24.8, ["10", "20"]),
        ],
    )
    def test_both_prices(self, owner, mug, price, gross, change):
        found = row(owner, price=price, price_gross=gross)

        assert (found.changes, found.problems) == ({"price": change}, [])

    def test_both_prices_that_do_not_agree(self, owner, mug):
        found = row(owner, price=20, price_gross=30)

        assert found.action == "ERROR"
        assert problems(found) == [("price_gross", "error")]

    def test_a_price_with_vat_too_large_is_an_error_of_the_price(
        self, owner, mug
    ):
        found = row(owner, price_gross=1e14)

        assert problems(found) == [("price", "error")]

    @pytest.mark.parametrize(
        ("cells", "with_vat"),
        [
            ({"price": 20}, ["12.4", "24.8"]),
            ({"price_gross": 24.8}, ["12.4", "24.8"]),
            ({"vat": 13}, ["12.4", "11.3"]),
            ({"discount_percent": 10}, None),
        ],
    )
    def test_the_price_with_vat_is_kept_beside_it(
        self, owner, mug, cells, with_vat
    ):
        Vat.objects.get_or_create(value=Decimal("13.0"))

        assert row(owner, **cells).with_vat == with_vat

    @pytest.mark.parametrize("cells", [{}, {"price_gross": 12.4}])
    def test_a_price_with_vat_in_the_column_without(self, owner, mug, cells):
        found = row(owner, price=12.4, **cells)

        assert found.changes == {"price": ["10", "12.4"]}
        assert problems(found) == [("price", "warning")]
        assert text_of(found).startswith("This is what the product costs with")

    @pytest.mark.parametrize("cells", [{}, {"price": 10}])
    def test_a_new_rate_beside_the_price_with_the_old(self, owner, mug, cells):
        Vat.objects.get_or_create(value=Decimal("13.0"))

        found = row(owner, vat=13, price_gross=12.4, **cells)

        assert found.changes == {"vat": ["24", "13"]}
        assert text_of(found) == (
            "The VAT rate changes and the price without VAT stays, so the "
            "price with VAT becomes 11.30 and not 12.40."
        )

    def test_rounding_is_told(self, owner, mug):
        found = row(owner, price=12.3456)

        assert found.changes == {"price": ["10", "12.35"]}
        assert text_of(found) == "12.3456 is rounded to 12.35."

    def test_a_price_of_nothing_is_told(self, owner, mug):
        found = row(owner, price=0)

        assert (found.action, text_of(found)) == (
            "UPDATE",
            "The price becomes 0.",
        )

    def test_a_discount_on_a_price_of_nothing(self, owner, mug):
        found = row(owner, price=0, discount_percent=10)

        assert ("discount_percent", "error") in problems(found)

    def test_fifteen_percent_written_as_excel_keeps_it(self, owner, mug):
        found = row(owner, discount_percent=0.15)

        assert problems(found) == [("discount_percent", "warning")]
        assert text_of(found).startswith("This is less than one percent.")

    def test_a_reduction_without_thirty_days_on_record(self, owner, mug):
        ProductPriceSpell.objects.filter(product=mug).update(
            valid_from=timezone.now() - timedelta(days=5)
        )

        found = row(owner, discount_percent=20)

        assert (found.action, problems(found)) == (
            "UPDATE",
            [("discount_percent", "warning")],
        )
        assert text_of(found).startswith("Your store will show no earlier")

    @pytest.mark.parametrize("may_set_cost", [True, False])
    def test_the_cost_price_is_the_owners(self, owner, mug, may_set_cost):
        content = csv_file(["sku", "cost_price"], ["mug", "3,33"])

        this = uploaded(owner, content, may_set_cost=may_set_cost)

        [found] = rows_of(this)
        assert this.job.with_cost_price is may_set_cost
        if may_set_cost:
            assert found.changes == {"cost_price": ["4", "3.33"]}
            assert this.notices == []
        else:
            assert (found.changes, found.problems) == ({}, [])
            assert [each["text"] for each in this.notices] == [
                "The cost prices are not read: only an owner can change them."
            ]


class TestStock:
    def test_one_nobody_changed_in_the_file_is_left_alone(self, owner, mug):
        found = row(owner, stock=12, stock_exported=12)

        assert (found.action, found.problems) == ("UNCHANGED", [])

    def test_one_changed_in_the_file_alone(self, owner, mug):
        found = row(owner, stock=20, stock_exported=8)

        assert (found.changes, found.problems) == ({"stock": [8, 20]}, [])

    def test_one_changed_on_both_sides(self, owner, mug):
        found = row(owner, stock=20, stock_exported=12)

        assert found.changes == {"stock": [8, 20]}
        assert text_of(found) == (
            "The stock was 12 at the export and is 8 now. The file sets it "
            "to 20."
        )

    @pytest.mark.parametrize(
        ("cells", "sets_stock"),
        [
            ({"stock": 20}, True),
            ({"stock": 20, "stock_exported": None}, True),
            ({"stock": 20, "stock_exported": "#CLEAR"}, True),
            ({"stock": 20, "stock_exported": 12}, False),
            # Zero is a number that was said.
            ({"stock": 20, "stock_exported": 0}, False),
            ({"stock": 8}, False),
            ({"price": 9}, False),
        ],
    )
    def test_whether_the_sales_since_are_lost(
        self, owner, mug, cells, sets_stock
    ):
        found = row(owner, **cells)

        assert found.sets_stock is sets_stock
        assert [each for each in found.problems if each["blocks"]] == []

    def test_one_below_what_checkouts_hold(self, owner, mug):
        StockReservation.objects.create(
            product=mug,
            quantity=3,
            session_id="s",
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        found = row(owner, stock=2)

        assert problems(found) == [("stock", "warning")]
        assert text_of(found) == "Open checkouts hold 3 of this product."


@pytest.mark.parametrize(
    ("code", "cell"),
    [
        ("0036000291452", 36000291452),
        ("2E10", 2e10),
        ("12.50", "12,5"),
        ("5201234567890123", "5201234567890120"),
    ],
)
def test_a_code_taken_for_a_number_is_left_as_it_is(owner, mug, code, cell):
    Product.objects.filter(pk=mug.pk).update(mpn=code)

    found = row(owner, mpn=cell)

    assert (found.action, found.changes) == ("UNCHANGED", {})
    assert problems(found) == [("mpn", "warning")]
    assert text_of(found) == (
        "A spreadsheet took this code for a number. It is left as it is: "
        f"{code}."
    )


class TestCodesThatLookShortened:
    @pytest.mark.parametrize("code", ["2E10", "7E3", "5,20E+12"])
    def test_one_the_store_has_is_a_code(self, owner, mug, code):
        Product.objects.filter(pk=mug.pk).update(
            sku=code, external_reference=code, mpn=code
        )

        found = row(owner, sku=code, external_reference=code, mpn=code, stock=9)

        assert (found.changes, found.problems) == ({"stock": [8, 9]}, [])

    def test_one_the_store_does_not_have(self, owner, mug):
        by_sku = row(owner, sku="5,20E+12", price=5)
        by_reference = row(
            owner, sku=None, external_reference="5,20E+12", price=5
        )
        given = row(owner, external_reference="5,20E+12")

        assert [
            (each.action, problems(each), each.problems[0]["text"][:35])
            for each in (by_sku, by_reference, given)
        ] == [
            (
                "ERROR",
                [(column, "error")],
                "The spreadsheet shortened this code",
            )
            for column in ("sku", "external_reference", "external_reference")
        ]


@pytest.mark.parametrize("cell", ["10-Δεκ", "Dec-10", "10/12/2026"])
def test_a_code_that_became_a_date_is_told(owner, mug, cell):
    found = row(owner, mpn=cell)

    assert found.changes == {"mpn": ["M-1", cell]}
    assert problems(found) == [("mpn", "warning")]
    assert text_of(found).startswith("This looks like a date.")


class TestZerosBeforeACode:
    """A file about 00123 that says 123, in a store that has both."""

    @pytest.fixture
    def both(self, mug) -> Product:
        ProductFactory(sku="00123", external_reference="007")
        Product.objects.filter(pk=mug.pk).update(
            sku="123", external_reference="7"
        )
        return mug

    @pytest.mark.parametrize(
        ("codes", "column", "other"),
        [
            ({"sku": "123"}, "sku", "00123"),
            (
                {"sku": None, "external_reference": 7},
                "external_reference",
                "007",
            ),
        ],
    )
    def test_the_other_product_is_named(
        self, owner, both, codes, column, other
    ):
        found = row(owner, **codes, stock=9)

        assert (found.product_id, found.action) == (both.pk, "UPDATE")
        assert problems(found) == [(column, "warning")]
        assert text_of(found) == (
            f"Another product has the code {other}. If a spreadsheet removed "
            "its zeros, this row is about that one."
        )

    def test_not_for_a_row_that_changes_nothing(self, owner, both):
        assert row(owner, sku="123", stock=8).problems == []

    def test_not_for_a_code_with_its_zeros(self, owner, both):
        assert row(owner, sku="00123", stock=9999).problems == []

    def test_not_for_a_product_that_was_deleted(self, owner, both):
        Product.objects.get(sku="00123").delete()

        assert row(owner, sku="123", stock=9).problems == []


class TestAMeasureWithThreeDecimals:
    def test_how_it_is_read_is_told(self, owner, mug):
        found = row(owner, weight_kg="1,250")

        assert found.changes == {"weight_kg": ["1", "1.25"]}
        assert text_of(found) == "This is read as 1.25 and not as 1250."

    @pytest.mark.parametrize("cell", ["0,250", 1.235])
    def test_one_that_can_only_mean_one_thing(self, owner, mug, cell):
        assert row(owner, weight_kg=cell).problems == []

    def test_our_own_is_no_change(self, owner, mug):
        Product.objects.filter(pk=mug.pk).update(weight=Weight(kg=1.235))

        found = row(owner, weight_kg="1,235")

        assert (found.action, found.problems) == ("UNCHANGED", [])


def test_a_discount_with_three_decimals_is_read_without_a_word(owner, mug):
    """Only a weight, a size and a net quantity can be meant as thousands."""
    found = row(owner, discount_percent="5.500")

    assert found.changes == {"discount_percent": ["0", "5.5"]}
    assert found.problems == []


class TestANetQuantityWithThreeDecimals:
    @pytest.mark.parametrize("cell", ["1.500", "1,500"])
    def test_one_that_can_be_thousands_is_refused(self, owner, mug, cell):
        """1.5 g for 1500 g would make the price per kilogram a thousand
        times what it is."""
        found = row(owner, net_quantity=cell, net_quantity_unit="g")

        assert found.action == "ERROR"
        assert text_of(found) == (
            "This can be 1500 or 1,5. Write 1500 for the first, or 1,5 for "
            "the second."
        )

    @pytest.mark.parametrize(
        ("cell", "read"),
        [("0,018", "0.018"), (1.488, "1.488"), ("1,4880", "1.488")],
    )
    def test_one_that_can_only_mean_one_thing(self, owner, mug, cell, read):
        found = row(owner, net_quantity=cell, net_quantity_unit="m3")

        assert found.problems == []
        assert found.changes["net_quantity"] == [None, read]

    def test_our_own_is_no_change(self, owner, mug):
        Product.objects.filter(pk=mug.pk).update(
            net_quantity=Decimal("1.488"), net_quantity_unit="m2"
        )

        found = row(owner, net_quantity="1,488", net_quantity_unit="m2")

        assert (found.action, found.problems) == ("UNCHANGED", [])


def test_a_text_in_a_language_without_a_name(owner, mug):
    alone = row(owner, seo_title_en="Mug")
    named = row(owner, seo_title_en="Mug", name_en="Mug")

    assert (alone.action, problems(alone)) == ("ERROR", [("name_en", "error")])
    assert (named.action, named.problems) == ("UPDATE", [])


def test_a_separator_inside_a_text(owner, mug):
    content = b"sku;name_el;price\nmug;A; B;5\n"

    [found] = rows_of(uploaded(owner, content))

    assert found.action == "ERROR"
    assert ("", "error") in problems(found)


def test_every_problem_of_a_row_is_told_at_once(owner, mug):
    found = row(owner, price="abc", stock=-1, name_el="x" * 300)

    assert sorted(problems(found)) == [
        ("name_el", "error"),
        ("price", "error"),
        ("stock", "error"),
    ]


@pytest.mark.parametrize(
    ("cells", "alerts"),
    [
        ({"price": 9}, True),
        ({"price": 11}, False),
        ({"discount_percent": 10}, True),
        ({"name_el": "x"}, False),
        ({"stock": 9}, False),
    ],
)
def test_what_can_send_an_alert_is_counted(owner, mug, cells, alerts):
    assert row(owner, **cells).may_alert is alerts


def test_back_in_stock_can_send_an_alert(owner, mug):
    Product.objects.filter(pk=mug.pk).update(stock=0)

    assert row(owner, stock=1).may_alert is True


@pytest.mark.parametrize(
    ("last_seen", "cells", "alerts"),
    [
        # Nobody can open it, and it does not return.
        ((12.4, 0), {"price": 9, "stock": 9}, False),
        ((12.4, 5), {"active": 1}, False),
        ((12.4, 5), {"active": 1, "price": 9}, True),
        ((9.92, 5), {"active": 1, "price": 9}, False),
        ((12.4, 0), {"active": 1}, True),
        # It was sold out only while nobody saw it.
        ((12.4, 5), {"active": 1, "stock": 9}, False),
        # A new one, never on sale before.
        ((None, None), {"active": 1, "price": 9}, False),
    ],
)
def test_what_can_send_an_alert_of_a_product_off_sale(
    owner, mug, last_seen, cells, alerts
):
    price, stock = last_seen
    Product.objects.filter(pk=mug.pk).update(
        active=False,
        off_sale_price=price,
        off_sale_own_price=price,
        off_sale_stock=stock,
    )

    assert row(owner, **cells).may_alert is alerts
