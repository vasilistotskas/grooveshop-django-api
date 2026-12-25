"""The names an import makes: how many, how they are typed, what the page says
of them, and what staff do to them meanwhile."""

from __future__ import annotations

import io
import unicodedata
from decimal import Decimal
from typing import Any
from unittest import mock

import pytest
from django.urls import reverse

from product.catalogue import given_back, imports, making
from product.catalogue.rows import Shared
from product.enum.catalogue import CatalogueJobError, CatalogueJobStatus
from product.models import (
    Attribute,
    AttributeValue,
    Brand,
    CatalogueImport,
    Product,
    ProductCategory,
)
from tag.models.tag import Tag
from tests.integration.product.catalogue.store import (
    attribute,
    category,
    group,
    named,
    tag,
    value,
)
from tests.integration.product.catalogue.test_admin import client_of
from tests.integration.product.catalogue.test_import_relations import product
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    requested,
    rows_of,
    uploaded,
)
from vat.models import Vat


@pytest.fixture(autouse=True)
def vat() -> Vat:
    return Vat.objects.get_or_create(value=Decimal("24.0"))[0]


@pytest.fixture
def cup() -> Product:
    made = product("cup", mpn="")
    made.product_attributes.all().delete()
    made.tags.all().delete()
    return made


def shown(owner, this: CatalogueImport) -> str:
    url = reverse("admin:product_cataloguejob_change", args=[this.job_id])
    return " ".join(client_of(owner).get(url).content.decode().split())


class TestHowMany:
    def file(self, owner, *tags: str) -> CatalogueImport:
        return uploaded(
            owner, csv_file(["sku", "tags"], ["cup", " | ".join(tags)])
        )

    def test_more_than_the_limit_is_refused_in_words(
        self, owner, cup, settings
    ):
        settings.CATALOGUE_IMPORT_MAX_NEW_NAMES = 3
        tag("εδώ")

        # One of the store is not new.
        assert self.file(owner, "εδώ", "a", "b", "c").to_update == 1
        this = self.file(owner, "a", "b", "c", "d")

        assert (this.job.status, this.job.error_code) == ("FAILED", "REFUSED")
        assert this.refusal == (
            "The file would create more than 3 brands, tags, categories, "
            "attributes and values. Look whether each column has what its "
            "name says, or import it in parts."
        )
        assert this.names.count() == 0

    @pytest.mark.parametrize(
        "where",
        ["product.catalogue.making._create", "product.catalogue.imports.Known"],
    )
    def test_too_little_memory_ends_the_import_and_not_the_worker(
        self, owner, cup, where
    ):
        this = self.file(owner, "a")
        imports.start_applying(
            this.job_id, owner, skip_errors=False, may_set_cost=False
        )
        if where.endswith("Known"):
            assert imports.apply_chunk(this.job_id) is True

        with mock.patch(where, side_effect=MemoryError):
            assert imports.apply_chunk(this.job_id) is False

        this.refresh_from_db()
        this.job.refresh_from_db()
        assert (this.job.status, this.job.error_code, this.is_busy) == (
            CatalogueJobStatus.FAILED,
            CatalogueJobError.UNEXPECTED,
            False,
        )
        assert this.refusal.startswith("It needs more memory than an import")
        assert [row.state for row in rows_of(this)] == ["WAITING"]

    @pytest.mark.parametrize(
        ("many", "check", "why"),
        [
            (2, True, "Το κατάστημά σας έχει υπερβολικά πολλά ονόματα"),
            (2, False, "Το κατάστημά σας έχει υπερβολικά πολλά ονόματα"),
            (3, True, "Το αρχείο είναι πολύ μεγάλο για να διαβαστεί."),
            (3, False, "Χρειάζεται περισσότερη μνήμη από όση επιτρέπεται"),
        ],
        ids=["check-names", "apply-names", "check-file", "apply-rest"],
    )
    def test_why_there_was_not_enough_memory(
        self, owner, cup, monkeypatch, many, check, why
    ):
        """To who uploaded the file, in their language. A store with many
        names fills it with a file of one row."""
        monkeypatch.setattr(imports, "MANY_NAMES", many)
        for model in (Brand, ProductCategory, Attribute, Tag):
            model.objects.all().delete()
        for name in "abc":
            tag(name)
        job = requested(
            owner, csv_file(["sku", "tags"], ["cup", "a"]), language="el"
        )
        if not check:
            assert imports.check(job.pk) is True
            imports.start_applying(
                job.pk, owner, skip_errors=False, may_set_cost=False
            )

        with mock.patch.object(Shared, "load", side_effect=MemoryError):
            (imports.check if check else imports.apply_chunk)(job.pk)

        this = CatalogueImport.objects.get(job=job)
        job.refresh_from_db()
        assert job.status == CatalogueJobStatus.FAILED
        assert this.refusal.startswith(why)
        assert this.is_busy is False

    def test_a_row_is_not_what_lacks_memory(self, owner, cup):
        this = uploaded(owner, csv_file(["sku", "mpn"], ["cup", "M"]))
        imports.start_applying(
            this.job_id, owner, skip_errors=False, may_set_cost=False
        )

        with mock.patch.object(
            imports, "save_changes", side_effect=MemoryError
        ):
            assert imports.apply_chunk(this.job_id) is False

        assert [row.state for row in rows_of(this)] == ["WAITING"]


def test_accents_typed_in_two_ways_are_one_name(owner):
    """A Mac types the accent apart from its letter; they look the same."""
    word = "Κούπα καφέ"
    apart = unicodedata.normalize("NFD", word)
    assert apart != word
    columns = ["category", "brand", "tags", "attributes", "variant_group"]

    def line(sku: str, name: str) -> list[Any]:
        cells = [name, name, name, f"{name}: {name}", name]
        return [sku, "Νέο", 5, 24, *cells]

    this = uploaded(
        owner,
        csv_file(
            ["sku", "name_el", "price", "vat", *columns],
            line("a", word),
            line("b", apart),
        ),
        create_structure=True,
    )
    assert sorted(this.names.values_list("kind", "rows", "near")) == [
        ("ATTRIBUTE", 2, ""),
        ("BRAND", 2, ""),
        ("CATEGORY", 2, ""),
        ("GROUP", 2, ""),
        ("TAG", 2, ""),
        ("VALUE", 2, ""),
    ]

    this = apply_all(this, owner)

    assert (this.created, this.failed) == (2, 0)
    assert [
        model.objects.count()
        for model in (ProductCategory, Brand, Tag, Attribute, AttributeValue)
    ] == [1, 1, 1, 1, 1]
    assert Brand.objects.get().name == word


def test_a_title_typed_the_other_way_is_no_change(owner):
    apart = unicodedata.normalize("NFD", "Κούπες")
    held = group(apart)
    product("cup", variant_group=held)

    this = uploaded(
        owner,
        csv_file(["sku", "variant_group_name_el"], ["cup", "Κούπες"]),
    )

    assert (this.to_update, this.names.count()) == (0, 0)


class TestWhatThePageSays:
    @pytest.mark.parametrize(
        ("publish_new", "said"),
        [
            (False, "New products and categories stay hidden until"),
            (
                True,
                (
                    "New products and categories appear in the store at once, "
                    "but not a product that the file hides."
                ),
            ),
        ],
    )
    def test_a_new_category_of_products_there_are(
        self, owner, cup, publish_new, said
    ):
        this = uploaded(
            owner,
            csv_file(["sku", "category"], ["cup", "Νέα"]),
            create_structure=True,
            publish_new=publish_new,
        )

        assert this.to_create == 0
        assert said in shown(owner, this)

    def test_not_without_one(self, owner, cup):
        this = uploaded(owner, csv_file(["sku", "tags"], ["cup", "νέο"]))

        assert "New products and categories" not in shown(owner, this)

    def test_the_language_a_new_name_is_written_in(self, owner, cup):
        said = "as its name in your store's language (Greek)."
        tags = uploaded(owner, csv_file(["sku", "tags"], ["cup", "Gift"]))
        tied = uploaded(
            owner, csv_file(["sku", "variant_group"], ["cup", "μαζί"])
        )

        assert said in shown(owner, tags).replace("&#x27;", "'")
        assert said not in shown(owner, tied).replace("&#x27;", "'")

    def test_the_title_of_a_group_given_by_its_number(self, owner):
        """In a CSV nothing says that the number is another store's."""
        now, other, nameless = group("Κούπες"), group("Άσχετα"), group("")
        product("cup", variant_group=now)
        product("jug", variant_group=now)
        this = uploaded(
            owner,
            csv_file(
                ["sku", "variant_group"],
                ["cup", f"#{other.pk}"],
                ["jug", f"#{nameless.pk}"],
            ),
        )

        page = shown(owner, this)

        assert f"<del>#{now.pk} (Κούπες)</del>" in page
        assert f"#{other.pk} (Άσχετα)</ins>" in page
        assert f"#{nameless.pk}</ins>" in page

    def test_a_new_title_of_a_group_can_be_undone(self, owner):
        held = group("Κούπες")
        product("cup", variant_group=held)
        this = uploaded(
            owner, csv_file(["sku", "variant_group_name_el"], ["cup", "Άλλο"])
        )

        assert "An undo gives variant groups their titles back" in shown(
            owner, this
        )


class TestAPathInTwoLanguages:
    @pytest.fixture(autouse=True)
    def cups(self) -> ProductCategory:
        home = category("Σπίτι", en="Home")
        category("Κήπος", en="Garden")
        return category("Κούπες", home, en="Cups")

    @pytest.mark.parametrize(
        ("path", "near"),
        [
            ("Σπίτι > Cups", "Σπίτι > Κούπες"),
            ("Home > Κουπες", "Σπίτι > Κούπες"),
            ("Κήπος > Cups", ""),
            ("Σπίτι > Πιάτα", ""),
        ],
    )
    def test_the_one_it_is_close_to_is_named(self, owner, cup, path, near):
        this = uploaded(
            owner,
            csv_file(["sku", "category"], ["cup", path]),
            create_structure=True,
        )

        assert list(this.names.values_list("name", "near")) == [(path, near)]

    def test_not_one_of_two(self, owner, cup, cups):
        category("Φλιτζάνια", cups.parent, en="Cups")

        this = uploaded(
            owner,
            csv_file(["sku", "category"], ["cup", "Σπίτι > Cups"]),
            create_structure=True,
        )

        assert this.names.get().near == ""


def test_what_was_renamed_since_goes_back(owner, cup):
    """The names are other ones by the time the file is imported."""
    old = category("Παλιά")
    brand = Brand.objects.create(name="Παλιά")
    size = attribute("Μέγεθος", "M")
    label = tag("παλιά")
    Product.objects.filter(pk=cup.pk).update(category=old, brand=brand)
    cup.tags.create(tag=label)
    cup.product_attributes.create(attribute_value=size.values.get())
    for name in ("Νέα", "Άλλη"):
        category(name)
    value(size, "L")
    columns = ["category", "brand", "tags", "attributes"]
    this = uploaded(
        owner,
        csv_file(["sku", *columns], ["cup", "Νέα", "Νέα", "νέα", "Μέγεθος: L"]),
    )
    this = apply_all(this, owner)
    assert this.applied == 1
    named(old, el="Μετονομασμένη")
    named(size, el="Νούμερο")
    named(label, "label", el="μετονομασμένη")
    Brand.objects.filter(pk=brand.pk).update(name="Μετονομασμένη")
    file = io.BytesIO()
    given_back.write_before(this, file)

    again = apply_all(uploaded(owner, file.getvalue()), owner)

    back = Product.objects.get(pk=cup.pk)
    assert (again.applied, again.with_errors) == (1, 0)
    assert (back.category, back.brand) == (old, brand)
    assert [each.tag for each in back.tags.all()] == [label]
    assert [
        link.attribute_value.safe_translation_getter(
            "value", language_code="el"
        )
        for link in back.product_attributes.all()
    ] == ["M"]


def test_what_staff_had_set_already_does_not_go_back(owner, cup):
    old, new = category("Παλιά"), category("Νέα")
    Product.objects.filter(pk=cup.pk).update(category=old)
    this = uploaded(
        owner,
        csv_file(["sku", "category", "tags"], ["cup", "Νέα", "νέα"]),
    )
    Product.objects.filter(pk=cup.pk).update(category=new)

    this = apply_all(this, owner)

    [row] = rows_of(this)
    assert (row.state, row.wrote, row.left) == ("APPLIED", ["tags"], [])


class TestStaffMeanwhile:
    """Made by hand after the task read the names of the store."""

    CASES = (
        ("brand", "Νέα", lambda: Brand.objects.create(name="ΝΈΑ"), Brand),
        ("tags", "νέα", lambda: tag("νέα"), Tag),
        ("category", "Νέα", lambda: category("Νέα"), ProductCategory),
        ("attributes", "Νέο:", lambda: attribute("Νέο"), Attribute),
        (
            "attributes",
            "Υλικό: Πηλός",
            lambda: value(
                Attribute.objects.get(translations__name="Υλικό"), "Πηλός"
            ),
            AttributeValue,
        ),
    )

    def imported(self, owner, column, cell, by_hand) -> CatalogueImport:
        attribute("Υλικό")
        this = uploaded(
            owner,
            csv_file(["sku", column, "mpn"], ["cup", cell, "M"]),
            create_structure=True,
        )
        assert this.names.count() == 1
        real = making._found

        def then_by_hand(*args):
            try:
                return real(*args)
            finally:
                by_hand()

        with mock.patch.object(making, "_found", then_by_hand):
            return apply_all(this, owner)

    @pytest.mark.parametrize(
        ("column", "cell", "by_hand", "model"),
        CASES,
        ids=["brand", "tag", "category", "attribute", "value"],
    )
    def test_theirs_is_used(self, owner, cup, column, cell, by_hand, model):
        before = model.objects.count() + (model is Attribute)

        this = self.imported(owner, column, cell, by_hand)

        assert model.objects.count() == before + 1
        assert this.names.get().state == "THERE"
        assert (this.applied, this.failed) == (1, 0)

    def test_two_of_theirs_are_not_chosen_from(self, owner, cup):
        this = self.imported(
            owner, "tags", "νέα", lambda: (tag("νέα"), tag("νέα"))
        )

        assert Tag.objects.count() == 2
        assert this.names.get().state == "LEFT"
        assert this.failed == 1
