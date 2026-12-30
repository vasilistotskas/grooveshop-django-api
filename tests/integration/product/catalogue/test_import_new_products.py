"""New products from a file (cases 1 to 8 and 19 to 25 of django#1251)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest import mock

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from djmoney.money import Money
from measurement.measures import Distance, Weight

from order.inventory.stock import StockManager
from order.models.stock_log import StockLog
from product.catalogue import imports, making, purging
from product.enum.catalogue import CatalogueFileFormat, CatalogueJobStatus
from product.factories.product import ProductFactory
from product.models import (
    Attribute,
    AttributeValue,
    Brand,
    CatalogueImport,
    CatalogueImportRow,
    Product,
    ProductCategory,
    ProductHighlight,
    ProductPriceSpell,
    ProductVariantGroup,
)
from product.models.translation import ProductTranslation
from tag.models.tag import Tag
from tag.models.tagged_item import TaggedItem
from tests.integration.product.catalogue.files import export
from tests.integration.product.catalogue.store import category, named, tag
from tests.integration.product.catalogue.test_admin import client_of
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    problems,
    requested,
    rows_of,
    uploaded,
    xlsx_file,
)
from vat.models import Vat

NEEDED = {"name_el": "Κούπα καφέ 12", "price": 10, "vat": 24}


@pytest.fixture(autouse=True)
def vat() -> Vat:
    return Vat.objects.get_or_create(value=Decimal("24.0"))[0]


def file_of(**cells: Any) -> bytes:
    return xlsx_file(list(cells), list(cells.values()))


def row(owner, **cells: Any) -> CatalogueImportRow:
    [found] = rows_of(uploaded(owner, file_of(**cells), may_set_cost=True))
    return found


def made(owner, *, choices: dict[str, Any] | None = None, **cells) -> Product:
    """The product of a row, applied."""
    this = uploaded(
        owner,
        file_of(**{"sku": "new", **NEEDED, **cells}),
        may_set_cost=True,
        create_structure=True,
        **(choices or {}),
    )
    this = apply_all(this, owner)
    assert [
        each.problems for each in rows_of(this) if each.state != "APPLIED"
    ] == []
    [found] = rows_of(this)
    return Product.objects.get(pk=found.product_id)


def written() -> list:
    """Every row an import could write."""
    return [
        list(model.objects.order_by("pk").values())
        for model in (
            Product,
            ProductTranslation,
            Product.history.model,
            StockLog,
            ProductPriceSpell,
            Brand,
            Tag,
            TaggedItem,
            ProductCategory,
            Attribute,
            AttributeValue,
            ProductVariantGroup,
            ProductHighlight,
        )
    ]


class TestARowOfANewProduct:
    def test_it_is_created_hidden(self, owner):
        found = row(owner, sku="new", **NEEDED)

        assert (found.action, found.product_id, found.problems) == (
            "CREATE",
            None,
            [],
        )
        assert found.changes == {
            "sku": [None, "new"],
            "name_el": [None, "Κούπα καφέ 12"],
            "price": [None, "10"],
            "vat": [None, "24"],
            "active": [None, 0],
        }
        assert Product.objects.count() == 0

    @pytest.mark.parametrize(
        ("left_out", "said"),
        [
            (["name_el"], "name_el"),
            (["price"], "price"),
            (["vat"], "vat"),
            (["name_el", "price", "vat"], "name_el, price, vat"),
        ],
    )
    def test_what_it_needs(self, owner, left_out, said):
        found = row(
            owner,
            sku="new",
            name_en="Mug",
            **{key: NEEDED[key] for key in NEEDED if key not in left_out},
        )

        assert found.action == "ERROR"
        assert [each["text"] for each in found.problems] == [
            f"No product has this code. To create one, fill in its {said} too."
        ]

    def test_a_price_with_vat_is_a_price(self, owner):
        found = row(owner, sku="new", name_el="Κούπα", price_gross=12.4, vat=24)

        assert (found.action, found.changes["price"]) == (
            "CREATE",
            [None, "10"],
        )

    def test_a_wrong_cell_is_told_and_not_called_missing(self, owner):
        found = row(owner, sku="new", name_el="Κούπα", price="abc", vat=99)

        assert problems(found) == [("price", "error"), ("vat", "error")]

    def test_a_rate_the_store_does_not_have(self, owner):
        found = row(owner, sku="new", **{**NEEDED, "vat": 99})

        assert problems(found) == [("vat", "error")]
        assert not Vat.objects.filter(value=99).exists()

    @pytest.mark.parametrize("rate", [99, -100])
    def test_no_price_is_worked_out_with_a_rate_it_does_not_have(
        self, owner, rate
    ):
        cells = {**NEEDED, "vat": rate, "price": None, "price_gross": 24.8}

        found = row(owner, sku="new", **cells)

        assert (found.action, problems(found)) == ("ERROR", [("vat", "error")])

    def test_by_an_external_reference_alone(self, owner):
        content = file_of(external_reference="woo:7", **NEEDED)
        apply_all(uploaded(owner, content), owner)

        found = Product.objects.get(external_reference="woo:7")
        again = uploaded(owner, content)
        assert len(found.sku) == 36
        assert (again.to_create, again.to_update, again.unchanged) == (0, 0, 1)

    def test_a_deleted_product_is_not_made_again(self, owner):
        ProductFactory(sku="old").delete()

        found = row(owner, sku="old", **NEEDED)

        assert (found.action, found.problems[0]["text"]) == (
            "ERROR",
            "This product was deleted.",
        )

    @pytest.mark.parametrize(
        ("there", "given"),
        [("00123", 123), ("123", "00123"), ("0", "00"), ("000", 0)],
    )
    def test_a_code_but_for_its_zeros_is_no_second_product(
        self, owner, there, given
    ):
        ProductFactory(sku=there)

        found = row(owner, sku=given, **NEEDED)

        assert problems(found) == [("sku", "error")]
        assert f"A product has the code {there}:" in found.problems[0]["text"]

    @pytest.mark.parametrize("column", ["sku", "external_reference"])
    def test_a_new_code_in_two_rows_but_for_its_zeros(
        self, owner, monkeypatch, column
    ):
        monkeypatch.setattr(imports, "CHECK_CHUNK", 1)
        content = csv_file(
            [column, *NEEDED],
            *([code, *NEEDED.values()] for code in ("00123", "123", "124")),
        )

        found = rows_of(uploaded(owner, content))

        assert [problems(each) for each in found] == [
            [(column, "error")],
            [(column, "error")],
            [],
        ]
        assert found[0].problems[0]["text"] == (
            "Rows 2, 3 have the same code but for the zeros it starts with, "
            "which a spreadsheet may have changed."
        )

    def test_two_products_may_be_given_such_references(self, owner):
        """Only a new product can be one the store was to have already."""
        for sku in ("mug", "cup"):
            ProductFactory(sku=sku)
        content = xlsx_file(
            ["sku", "external_reference"], ["mug", "00123"], ["cup", "123"]
        )

        assert [
            each.problems for each in rows_of(uploaded(owner, content))
        ] == [
            [],
            [],
        ]

    def test_a_new_product_and_a_reference_given_to_another(self, owner):
        ProductFactory(sku="mug")
        content = xlsx_file(
            ["sku", "external_reference", *NEEDED],
            ["mug", "00123", None, None, None],
            ["cup", "123", *NEEDED.values()],
        )

        assert [
            problems(each) for each in rows_of(uploaded(owner, content))
        ] == [[("external_reference", "error")]] * 2

    @pytest.mark.parametrize("column", ["sku", "external_reference"])
    def test_a_new_code_in_two_rows(self, owner, monkeypatch, column):
        monkeypatch.setattr(imports, "CHECK_CHUNK", 1)
        head = [column, *NEEDED]
        line = ["same", *NEEDED.values()]

        found = rows_of(uploaded(owner, csv_file(head, line, line)))

        assert [problems(each) for each in found] == [[(column, "error")]] * 2

    @pytest.mark.parametrize(
        ("discount", "warned"),
        [(20, [("discount_percent", "warning")]), (0, [])],
    )
    def test_a_discount_has_no_earlier_price_yet(self, owner, discount, warned):
        found = row(owner, sku="new", discount_percent=discount, **NEEDED)

        assert (found.action, problems(found)) == ("CREATE", warned)

    @pytest.mark.parametrize(
        ("cells", "column"),
        [
            ({"gtin": "4006381333931", "no_identifiers": 1}, "no_identifiers"),
            ({"seo_title_en": "Mug"}, "name_en"),
            ({"sku": "x" * 101}, "sku"),
            ({"slug": "με κενά εδώ"}, "slug"),
            ({"stock": -1}, "stock"),
            ({"active": "#CLEAR"}, "active"),
        ],
    )
    def test_the_rules_of_a_product_hold(self, owner, cells, column):
        found = row(owner, **{"sku": "new", **NEEDED, **cells})

        assert problems(found) == [(column, "error")]

    @pytest.mark.parametrize("may_set_cost", [True, False])
    def test_the_cost_price_is_the_owners(self, owner, may_set_cost):
        this = uploaded(
            owner,
            file_of(sku="new", cost_price="3,33", **NEEDED),
            may_set_cost=may_set_cost,
        )

        [found] = rows_of(this)
        assert ("cost_price" in found.changes) is may_set_cost
        assert len(this.notices) == (0 if may_set_cost else 1)


class TestItsAddress:
    def test_it_is_made_from_the_name(self, owner):
        assert made(owner).slug == "koupa-kafe-12"

    def test_a_given_one(self, owner):
        assert made(owner, slug="cup").slug == "cup"

    def test_one_that_is_taken_is_no_second_address(self, owner):
        ProductFactory(slug="cup")

        assert problems(row(owner, sku="new", slug="cup", **NEEDED)) == [
            ("slug", "error")
        ]

    def test_one_that_two_new_products_give(self, owner):
        content = csv_file(
            ["sku", "slug", *NEEDED],
            ["a", "cup", *NEEDED.values()],
            ["b", "cup", *NEEDED.values()],
        )

        assert [
            problems(each) for each in rows_of(uploaded(owner, content))
        ] == [[("slug", "error")]] * 2

    def test_two_of_one_name(self, owner):
        content = csv_file(
            ["sku", *NEEDED], *([sku, *NEEDED.values()] for sku in "ab")
        )

        apply_all(uploaded(owner, content), owner)

        first, second = Product.objects.order_by("pk").values_list(
            "slug", flat=True
        )
        assert first == "koupa-kafe-12"
        assert second.startswith("koupa-kafe-12-")


class TestWhatIsWritten:
    def test_every_column(self, owner):
        found = made(
            owner,
            external_reference="woo:7",
            name_en="Coffee mug",
            description_el="<p>Ζεστή</p>",
            discount_percent=10,
            cost_price=4,
            stock=7,
            stock_exported=7,
            low_stock_threshold=2,
            category="Σπίτι > Κούπες",
            brand="Acme",
            attributes="Χρώμα: Κόκκινο | Μπλε",
            variant_group="κούπες",
            variant_group_name_el="Κούπα",
            tags="νέο | δώρο",
            highlights_el="Αντέχει | Πλένεται",
            seo_title_el="Κούπα",
            gtin="4006381333931",
            mpn="M-1",
            weight_kg="0,25",
            length_cm=7,
        )

        texts = {text.language_code: text for text in found.translations.all()}
        assert (found.sku, found.external_reference) == ("new", "woo:7")
        assert (texts["el"].name, texts["en"].name) == (
            "Κούπα καφέ 12",
            "Coffee mug",
        )
        assert texts["el"].description == "<p>Ζεστή</p>"
        assert texts["el"].seo_title == "Κούπα"
        assert (found.price, found.cost_price) == (
            Money(10, "EUR"),
            Money(4, "EUR"),
        )
        assert (found.discount_percent, found.vat.value) == (10, 24)
        assert (found.stock, found.low_stock_threshold) == (7, 2)
        assert (found.gtin, found.mpn) == ("4006381333931", "M-1")
        assert isinstance(found.weight, Weight)
        assert isinstance(found.length, Distance)
        assert (found.weight.kg, found.length.cm) == (0.25, pytest.approx(7))
        assert [
            each.safe_translation_getter("name", language_code="el")
            for each in found.category.get_ancestors(include_self=True)
        ] == ["Σπίτι", "Κούπες"]
        assert found.brand.name == "Acme"
        assert {
            link.attribute_value.safe_translation_getter(
                "value", language_code="el"
            )
            for link in found.product_attributes.all()
        } == {"Κόκκινο", "Μπλε"}
        assert found.variant_group.translations.get().name == "Κούπα"
        assert len(found.tag_ids) == 2
        assert found.highlights.count() == 2
        assert found.changed_by_id == owner.pk

    def test_the_stock_has_one_log_row_and_the_price_a_record(self, owner):
        found = made(owner, stock=7)

        [log] = StockLog.objects.all()
        [spell] = ProductPriceSpell.objects.filter(product=found)
        assert (log.stock_before, log.stock_after, log.reason_code) == (
            0,
            7,
            "catalogue_import",
        )
        assert spell.price.amount == found.effective_price == Decimal("12.40")
        last_history = found.history.last()
        assert last_history is not None
        assert last_history.history_change_reason.startswith(
            "catalogue import #"
        )

    def test_the_whole_file_our_export_writes_changes_nothing(self, owner):
        """Case 19, with each kind of row that shares a name."""
        home = category("Σπίτι", en="Home")
        category("Κούπες", home)
        found = made(
            owner,
            category="Σπίτι > Ποτήρια",
            brand="Acme",
            attributes="Χρώμα: Κόκκινο",
            tags="νέο | #1 σε πωλήσεις",
            variant_group="κούπες",
            variant_group_name_el="Κούπα",
            highlights_el="Αντέχει |  | Πλένεται",
            highlights_en=" | Strong | ",
            description_el="<p>α\r\nβ</p>",
        )
        cups = ProductFactory(num_images=1, num_tags=2)
        twin = category("Ποτήρια", home)
        Product.objects.filter(pk=cups.pk).update(category=twin)
        cups.tags.create(tag=tag("νέο"))
        cups.tags.create(tag=named(Tag(), "label"))
        before = written()

        for file_format in CatalogueFileFormat:
            job = export(owner, [found, cups], file_format)
            with job.file.open("rb") as file:
                this = uploaded(owner, file.read(), create_structure=True)
            assert [each.changes for each in rows_of(this)] == [{}, {}]
            assert [each.problems for each in rows_of(this)] == [[], []]
            assert (this.unchanged, this.names.count()) == (2, 0)
            with pytest.raises(imports.NotNow, match="nothing to change"):
                apply_all(this, owner)
        assert written() == before

    def test_the_same_file_again_writes_nothing(self, owner):
        """Also texts a save cleans: an imported page would change for ever."""
        content = file_of(
            sku="new",
            description_el='<p>Ζεστή</p><p style="color:red">α</p><h2></h2>',
            seo_description_el="Μια  <b>κούπα</b> &amp; άλλα",
            category="Κούπες",
            attributes="Χρώμα: Κόκκινο",
            tags="β | α",
            variant_group="κούπες",
            variant_group_name_el="Κούπα",
            highlights_el="α | β",
            stock=3,
            **NEEDED,
        )
        first = apply_all(
            uploaded(owner, content, create_structure=True), owner
        )
        before = written()

        again = uploaded(owner, content, create_structure=True)

        assert (first.created, first.applied) == (1, 0)
        assert (again.to_create, again.to_update, again.unchanged) == (0, 0, 1)
        assert [each.changes for each in rows_of(again)] == [{}]
        assert again.names.count() == 0
        assert written() == before

    def test_a_thousandth_of_the_work_for_each_row(self, owner):
        """Checking more new rows costs no more queries."""

        def queries(count: int) -> int:
            content = csv_file(
                ["sku", *NEEDED, "tags", "category"],
                *(
                    [f"{count}-{n}", *NEEDED.values(), f"t{n}", f"c{n}"]
                    for n in range(count)
                ),
            )
            job = requested(owner, content, create_structure=True)
            with CaptureQueriesContext(connection) as captured:
                imports.check(job.pk)
            job.refresh_from_db()
            assert job.status == CatalogueJobStatus.REVIEW
            assert [
                each.action
                for each in CatalogueImportRow.objects.filter(
                    catalogue_import__job=job
                )
            ] == ["CREATE"] * count
            return len(captured)

        queries(1)
        assert queries(2) == queries(30)


class TestWhoSeesThem:
    @pytest.mark.parametrize(
        ("publish_new", "active", "shown"),
        [
            (False, None, False),
            (False, 1, False),
            (True, None, True),
            (True, 1, True),
            (True, 0, False),
        ],
    )
    def test_only_when_the_upload_says_so(
        self, owner, publish_new, active, shown
    ):
        found = made(
            owner,
            active=active,
            category="Κούπες",
            choices={"publish_new": publish_new},
        )

        assert found.active is shown
        assert found.category.active is publish_new

    def test_a_hidden_one_is_in_no_list_sitemap_or_search(self, owner, client):
        hidden = made(owner, stock=5)
        shown = made(owner, sku="shown", stock=5, choices={"publish_new": True})

        listed = Product.objects.active().values_list("pk", flat=True)
        assert list(listed) == [shown.pk]
        assert [
            text.meili_filter()
            for product in (hidden, shown)
            for text in ProductTranslation.objects.filter(master=product)
        ] == [False, True]


class TestInterrupted:
    """A crash, a message twice, and names made by hand meanwhile."""

    HEAD = ["sku", *NEEDED, "category", "brand", "attributes", "variant_group"]

    def started(self, owner, *skus: str) -> CatalogueImport:
        this = uploaded(
            owner,
            csv_file(
                self.HEAD,
                *(
                    [sku, *NEEDED.values(), "Α > Β", "Acme", "Χ: 1", "μαζί"]
                    for sku in skus
                ),
            ),
            create_structure=True,
        )
        imports.start_applying(
            this.job_id, owner, skip_errors=False, may_set_cost=True
        )
        return this

    def counts(self) -> list[int]:
        return [
            model.objects.count()
            for model in (
                ProductCategory,
                Brand,
                Attribute,
                AttributeValue,
                ProductVariantGroup,
                Product,
            )
        ]

    def finish(self, this: CatalogueImport) -> CatalogueImport:
        while imports.apply_chunk(this.job_id):
            pass
        this.refresh_from_db()
        return this

    @pytest.mark.parametrize("before_the", [1, 2, 3, 4, 5, 6])
    def test_killed_between_any_two_names(self, owner, before_the):
        this = self.started(owner, "a", "b")
        real, calls = making._made, []

        def die(*args):
            calls.append(1)
            if len(calls) == before_the:
                raise SystemExit
            return real(*args)

        with (
            mock.patch.object(making, "_made", die),
            pytest.raises(SystemExit),
        ):
            imports.apply_chunk(this.job_id)
        assert this.names.exclude(state="WAITING").count() == before_the - 1

        this = self.finish(this)

        assert (this.created, this.failed) == (2, 0)
        assert self.counts() == [2, 1, 1, 1, 1, 2]

    def test_killed_between_the_names_and_the_rows(self, owner):
        this = self.started(owner, "a", "b")
        assert imports.apply_chunk(this.job_id) is True
        assert self.counts() == [2, 1, 1, 1, 1, 0]

        this = self.finish(this)

        assert this.created == 2
        assert self.counts() == [2, 1, 1, 1, 1, 2]
        assert set(this.names.values_list("state", flat=True)) == {"CREATED"}

    def test_a_row_that_fails_after_its_product_was_inserted(self, owner):
        content = csv_file(
            ["sku", *NEEDED, "stock"],
            *([sku, *NEEDED.values(), 3] for sku in "abc"),
        )
        real = StockManager.set_stock

        def refuse_b(product_id, *args, **kwargs):
            if Product.objects.get(pk=product_id).sku == "b":
                raise ValidationError("no")
            return real(product_id, *args, **kwargs)

        with mock.patch.object(StockManager, "set_stock", refuse_b):
            this = apply_all(uploaded(owner, content), owner)

        assert (this.created, this.failed) == (2, 1)
        assert set(Product.objects.values_list("sku", flat=True)) == {"a", "c"}
        assert [each.product_id is None for each in rows_of(this)] == [
            False,
            True,
            False,
        ]

    def test_a_row_delivered_twice(self, owner):
        this = self.started(owner, "a")
        ids = list(this.rows.values_list("pk", flat=True))
        self.finish(this)

        imports._apply_row(this, ids[0], imports.Known(), None)

        assert Product.objects.count() == 1

    def test_what_staff_made_meanwhile_is_used(self, owner):
        this = self.started(owner, "a")
        parent = category("Α")
        brand = Brand.objects.create(name="ACME")

        this = self.finish(this)

        found = Product.objects.get()
        assert found.brand_id == brand.pk
        assert found.category.parent_id == parent.pk
        assert self.counts() == [2, 1, 1, 1, 1, 1]
        states = dict(this.names.values_list("name", "state"))
        assert (states["Α"], states["Α > Β"], states["Acme"]) == (
            "THERE",
            "CREATED",
            "THERE",
        )

    def test_a_name_staff_gave_to_two_meanwhile(self, owner):
        this = self.started(owner, "a")
        category("Α")
        category("Α")

        this = self.finish(this)

        [found] = rows_of(this)
        assert (found.state, Product.objects.count()) == ("FAILED", 0)
        assert ProductCategory.objects.count() == 2
        assert this.names.get(name="Α > Β").state == "LEFT"

    def test_the_code_was_given_to_a_product_meanwhile(self, owner):
        this = self.started(owner, "a", "b")
        ProductFactory(sku="a", num_images=0)

        this = self.finish(this)

        first, second = rows_of(this)
        assert (first.state, second.state) == ("FAILED", "APPLIED")
        assert first.problems[0]["text"] == (
            "Another product has this SKU, reference or address now."
        )


def test_the_names_an_import_made_stay_on_record(owner):
    this = uploaded(owner, file_of(sku="new", tags="α", **NEEDED))
    waiting = uploaded(owner, file_of(sku="new", tags="β", **NEEDED))
    this = apply_all(this, owner)
    for each in (this, waiting):
        each.job.expires_at = each.job.created_at
        each.job.save()

    purging.purge()

    assert (
        this.names.get().made_id == Tag.objects.get(translations__label="α").pk
    )
    assert (waiting.names.count(), this.rows.count()) == (0, 0)


def test_the_page_lists_what_would_be_made(owner):
    category("Κούπες")
    this = uploaded(
        owner,
        file_of(
            sku="new",
            category="Κουπες",
            variant_group="μαζί",
            attributes="Χρώμα: <b>",
            **NEEDED,
        ),
        create_structure=True,
    )

    response = client_of(owner).get(
        reverse("admin:product_cataloguejob_change", args=[this.job_id])
    )

    shown = " ".join(response.content.decode().split())
    assert "The file would create 1 product." in shown
    assert "stay hidden until you show them" in shown
    assert 'Close to "Κούπες". Is it the same?' in shown.replace("&quot;", '"')
    assert "Without a title." in shown
    assert "Χρώμα: &lt;b&gt;" in shown
    assert "Create 1 product</" in shown.replace(" </", "</")
    assert [each["entry"].name for each in response.context["named"]] == [
        "Κουπες",
        "Χρώμα",
        "μαζί",
        "Χρώμα: <b>",
    ]
