"""Taking back, and going on with, an import that makes products and names."""

from __future__ import annotations

import io
from decimal import Decimal
from typing import Any
from unittest import mock

import psycopg
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.db import connection
from openpyxl import load_workbook

from product.catalogue import given_back, imports, locks, making
from product.enum.catalogue import CatalogueJobStatus
from product.models import (
    Brand,
    CatalogueImport,
    CatalogueJob,
    Product,
    ProductVariantGroup,
)
from tag.models.tag import Tag
from tests.integration.product.catalogue.files import cells_of, export
from tests.integration.product.catalogue.store import (
    attribute,
    category,
    group,
    tag,
)
from tests.integration.product.catalogue.test_import_relations import product
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    problems,
    rows_of,
    uploaded,
    xlsx_file,
)
from vat.models import Vat


@pytest.fixture(autouse=True)
def vat() -> Vat:
    return Vat.objects.get_or_create(value=Decimal("24.0"))[0]


def written(write, this: CatalogueImport) -> bytes:
    file = io.BytesIO()
    write(this, file)
    return file.getvalue()


def sheet_of(content: bytes) -> list[dict[str, Any]]:
    """Each row by its headings, without the empty cells."""
    sheet = load_workbook(io.BytesIO(content))["Products"]
    keys, *lines = sheet.iter_rows(values_only=True)
    return [
        {
            key: cell
            for key, cell in zip(keys, line, strict=True)
            if cell is not None
        }
        for line in lines
    ]


def start(this: CatalogueImport, owner) -> None:
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )


class TestTheValuesFromBefore:
    COLUMNS = (
        "category",
        "brand",
        "tags",
        "attributes",
        "variant_group",
        "highlights_el",
        "highlights_en",
    )

    def related(self, owner, of: Product) -> dict[str, Any]:
        """What the export of the product says in those columns."""
        [found] = cells_of(export(owner, [of]))
        return {key: found.get(key) for key in self.COLUMNS}

    @pytest.mark.parametrize("had_them", [True, False])
    def test_what_the_product_was_in_comes_back(self, owner, had_them):
        category("Σπίτι")
        for name in ("Παλιό", "Νέο"):
            category(name)
            tag(name)
            Brand.objects.create(name=name)
        attribute("Χρώμα", "Κόκκινο", "Μπλε")
        attribute("Μέγεθος", "M")
        first, second = group("Μία"), group("Άλλη")
        cup = product("cup")
        cup.product_attributes.all().delete()
        cup.tags.all().delete()
        cup.highlights.all().delete()
        old = ["Παλιό", "Παλιό", "Παλιό", "Χρώμα: Κόκκινο", f"#{first.pk}"]
        new = ["Νέο", "Νέο", "Νέο", "Χρώμα: Μπλε; Μέγεθος: M", f"#{second.pk}"]
        old += ["πρώτο | δεύτερο", "first"]
        new += ["άλλο", "other | more"]
        if had_them:
            apply_all(
                uploaded(
                    owner, csv_file(["sku", *self.COLUMNS], ["cup", *old])
                ),
                owner,
            )
        before = self.related(owner, cup)
        this = apply_all(
            uploaded(owner, csv_file(["sku", *self.COLUMNS], ["cup", *new])),
            owner,
        )
        assert this.applied == 1
        assert self.related(owner, cup) != before

        again = uploaded(owner, written(given_back.write_before, this))

        assert [problems(row) for row in rows_of(again)] == [[]]
        apply_all(again, owner)
        assert self.related(owner, cup) == before

    def test_a_new_product_had_none(self, owner):
        product("cup", mpn="")
        this = uploaded(
            owner,
            csv_file(
                ["sku", "name_el", "price", "vat", "mpn"],
                ["cup", "", "", "", "M"],
                ["new", "Νέο", 5, 24, "N"],
            ),
        )
        this = apply_all(this, owner)
        assert (this.created, this.applied) == (1, 1)

        assert sheet_of(written(given_back.write_before, this)) == [
            {"sku": "cup", "mpn": "#CLEAR"}
        ]


class TestGoingOn:
    HEAD = ("sku", "external_reference", "name_el", "price", "vat")

    def file(self, *more: str, rows: int = 3, **cells: Any) -> bytes:
        return csv_file(
            [*self.HEAD, *cells],
            *(
                [f"n{n}", "", f"Νέο {n}", 5 + n, 24, *cells.values()]
                for n in range(rows)
            ),
        )

    def test_the_rest_joins_the_group_that_was_made(self, owner, monkeypatch):
        monkeypatch.setattr(imports, "APPLY_CHUNK", 1)
        this = uploaded(owner, self.file(variant_group="Κούπες", brand="Νέα"))
        start(this, owner)
        assert imports.apply_chunk(this.job_id) is True
        assert imports.apply_chunk(this.job_id) is True
        imports.stop(this.job_id)
        first = Product.objects.get(sku="n0")

        rest = written(given_back.write_not_applied, this)

        assert sheet_of(rest) == [
            {
                "sku": f"n{n}",
                "name_el": f"Νέο {n}",
                "price": 5 + n,
                "vat": 24,
                "brand": "Νέα",
                "variant_group": f"#{first.variant_group_id}",
            }
            for n in (1, 2)
        ]
        done = apply_all(uploaded(owner, rest), owner)
        assert (done.created, done.failed) == (2, 0)
        assert set(
            Product.objects.values_list("variant_group_id", flat=True)
        ) == {first.variant_group_id}

    def test_a_title_that_was_not_given_yet_is_in_the_file(self, owner):
        this = uploaded(
            owner,
            self.file(
                rows=2, variant_group="Κούπες", variant_group_name_el="Τίτλος"
            ),
        )
        start(this, owner)
        imports.stop(this.job_id)

        rest = written(given_back.write_not_applied, this)

        assert [
            (each["variant_group"], each["variant_group_name_el"])
            for each in sheet_of(rest)
        ] == [("Κούπες", "Τίτλος")] * 2
        apply_all(uploaded(owner, rest), owner)
        [made] = {each.variant_group for each in Product.objects.all()}
        made.set_current_language("el")
        assert made.name == "Τίτλος"

    def test_a_title_of_the_group_it_is_in(self, owner):
        """The row says nothing new of the group but its title."""
        held = group("Παλιός")
        product("mug", mpn="", variant_group=held)
        product("cup", mpn="", variant_group=group("Άλλος"))
        content = csv_file(
            ["sku", "variant_group_name_el", "mpn"],
            ["mug", "Νέος", "M"],
            ["cup", "", "C"],
        )
        this = uploaded(owner, content)
        start(this, owner)
        imports.stop(this.job_id)

        rest = written(given_back.write_not_applied, this)

        assert sheet_of(rest) == [
            {
                "sku": "mug",
                "variant_group": f"#{held.pk}",
                "variant_group_name_el": "Νέος",
                "mpn": "M",
            },
            {"sku": "cup", "mpn": "C"},
        ]
        apply_all(uploaded(owner, rest), owner)
        titled = ProductVariantGroup.objects.get(pk=held.pk)
        titled.set_current_language("el")
        assert titled.name == "Νέος"

    def test_a_reference_is_not_written_as_a_sku(self, owner):
        this = uploaded(
            owner,
            csv_file(self.HEAD, ["", "woo:1", "Νέο", 5, 24]),
        )
        start(this, owner)
        imports.stop(this.job_id)

        [line] = sheet_of(written(given_back.write_not_applied, this))

        assert line["external_reference"] == "woo:1"
        assert "sku" not in line

    @pytest.mark.parametrize(
        ("publish_new", "said"), [(True, 0), (False, None)]
    )
    def test_what_the_file_hides_stays_hidden(self, owner, publish_new, said):
        this = uploaded(
            owner, self.file(rows=1, active=0), publish_new=publish_new
        )
        start(this, owner)
        imports.stop(this.job_id)

        [line] = sheet_of(written(given_back.write_not_applied, this))

        assert line.get("active") == said


class TestANameThatCannotBeMade:
    @pytest.fixture
    def this(self, owner) -> CatalogueImport:
        product("cup", mpn="")
        product("jug", mpn="")
        return uploaded(
            owner,
            csv_file(
                ["sku", "brand", "tags", "mpn"],
                ["cup", "Κακή", "", "M"],
                ["jug", "", "νέο", "M"],
            ),
        )

    def test_a_bug_with_one_leaves_it_and_its_rows(self, owner, this):
        real = making._create

        def broken(of, entry, missing):
            if entry.name == "Κακή":
                raise IndexError
            return real(of, entry, missing)

        with mock.patch.object(making, "_create", broken):
            this = apply_all(this, owner)

        assert [each.state for each in rows_of(this)] == ["FAILED", "APPLIED"]
        assert dict(this.names.values_list("name", "state")) == {
            "Κακή": "LEFT",
            "νέο": "CREATED",
        }
        assert this.job.status == CatalogueJobStatus.DONE

    @pytest.mark.parametrize("error", [SoftTimeLimitExceeded, ConnectionError])
    def test_what_is_not_about_the_name_is_not_its_failure(
        self, owner, this, error
    ):
        with (
            mock.patch.object(making, "_create", side_effect=error),
            pytest.raises(error),
        ):
            apply_all(this, owner)

        assert set(this.names.values_list("state", flat=True)) == {"WAITING"}

    def test_stopped_at_the_first(self, owner, this):
        real = making._create

        def stopped(of, entry, missing):
            CatalogueJob.objects.filter(pk=this.job_id).update(
                status=CatalogueJobStatus.STOPPED
            )
            return real(of, entry, missing)

        start(this, owner)
        with mock.patch.object(making, "_create", stopped):
            assert imports.apply_chunk(this.job_id) is False

        assert sorted(this.names.values_list("state", flat=True)) == [
            "CREATED",
            "WAITING",
        ]
        assert Brand.objects.filter(name="Κακή").exists()
        assert Tag.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_a_group_that_stays_locked_is_left(owner, monkeypatch):
    monkeypatch.setattr(locks, "LOCK_WAIT_MS", 200)
    held = group("Μία")
    product("cup", variant_group=held, mpn="")
    this = uploaded(
        owner,
        csv_file(
            ["sku", "variant_group", "variant_group_name_el", "mpn"],
            ["cup", f"#{held.pk}", "Άλλος", "M"],
        ),
    )

    with psycopg.connect(**connection.get_connection_params()) as other:
        other.execute(
            "SELECT 1 FROM product_productvariantgroup WHERE id = %s "
            "FOR UPDATE",
            [held.pk],
        )
        this = apply_all(this, owner)
        other.rollback()

    assert [each.state for each in this.names.all()] == ["LEFT"]
    assert this.job.status == CatalogueJobStatus.DONE


class TestTheCodesOfANewProduct:
    NEEDED = {"name_el": "Νέο", "price": 10, "vat": 24}

    def row(self, owner, **cells: Any):
        cells = {"sku": "new", **self.NEEDED, **cells}
        [found] = rows_of(
            uploaded(owner, xlsx_file(list(cells), list(cells.values())))
        )
        return found

    @pytest.mark.parametrize(
        ("cells", "column"),
        [
            ({"sku": "5,20E+12"}, "sku"),
            (
                {"sku": None, "external_reference": "5,20E+12"},
                "external_reference",
            ),
            ({"mpn": "5,20E+12"}, "mpn"),
        ],
    )
    def test_a_shortened_one_is_refused(self, owner, cells, column):
        found = self.row(owner, **cells)

        assert (found.action, problems(found)) == ("ERROR", [(column, "error")])
        assert found.problems[0]["text"].startswith(
            "The spreadsheet shortened this code."
        )

    def test_one_with_a_letter_e_is_a_code(self, owner):
        assert self.row(owner, sku="2E10", mpn="7E3").problems == []

    def test_a_date_is_told(self, owner):
        found = self.row(owner, mpn="10-Δεκ")

        assert (found.action, problems(found)) == (
            "CREATE",
            [("mpn", "warning")],
        )

    def test_its_price_with_vat_is_kept(self, owner):
        assert self.row(owner).with_vat == [None, "12.4"]
