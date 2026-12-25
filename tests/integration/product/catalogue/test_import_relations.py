"""The columns that name other rows of the store: what a name means, and what
is refused (cases 9 to 19 of django#1251)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest import mock

import pytest

from product.catalogue import imports
from product.factories.product import ProductFactory
from product.models import (
    Brand,
    CatalogueImport,
    CatalogueImportRow,
    Product,
    ProductAttribute,
    ProductCategory,
    ProductHighlight,
)
from product.models.price_spell import ProductPriceSpell
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import PromotionTrigger, TargetScope
from promotion.factories import PromotionFactory
from tag.models.tag import Tag
from tests.integration.product.catalogue.files import cells_of, export
from tests.integration.product.catalogue.store import (
    attribute,
    category,
    group,
    named,
    tag,
    value,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    problems,
    rows_of,
    uploaded,
    xlsx_file,
)


def product(sku: str, **fields: Any) -> Product:
    return ProductFactory(
        sku=sku,
        **{
            "category": None,
            "brand": None,
            "variant_group": None,
            "num_images": 0,
            "num_tags": 0,
            "discount_percent": Decimal(0),
            **fields,
        },
    )


@pytest.fixture
def mug() -> Product:
    made = product("mug")
    made.product_attributes.all().delete()
    made.tags.all().delete()
    made.highlights.all().delete()
    return made


def imported(owner, column: str, cell: Any, **choices: Any) -> CatalogueImport:
    return uploaded(owner, xlsx_file(["sku", column], ["mug", cell]), **choices)


def row(owner, column: str, cell: Any, **choices: Any) -> CatalogueImportRow:
    [found] = rows_of(imported(owner, column, cell, **choices))
    return found


def why(found: CatalogueImportRow) -> str:
    [problem] = found.problems
    assert problem["blocks"]
    return problem["text"]


def names(this: CatalogueImport) -> list[tuple[str, str, int, str]]:
    return list(this.names.values_list("kind", "name", "rows", "near"))


def tags_of(some: Product) -> list[str]:
    return sorted(
        Tag.objects.filter(pk__in=some.tag_ids).values_list(
            "translations__label", flat=True
        )
    )


def values_of(some: Product) -> set[int]:
    return set(
        some.product_attributes.values_list("attribute_value_id", flat=True)
    )


class TestOneNameOfSeveral:
    """Two rows of one name: refused with their numbers, and a number picks
    one."""

    def test_two_categories_of_one_path(self, owner, mug):
        home = category("Σπίτι")
        first, second = category("Κούπες", home), category("Κούπες", home)

        found = row(owner, "category", "Σπίτι > Κούπες")

        assert (found.action, problems(found)) == (
            "ERROR",
            [("category", "error")],
        )
        assert why(found) == (
            f'Your store has "Σπίτι > Κούπες" more than once: #{first.pk}, '
            f"#{second.pk}. Write the number of the one you mean instead of "
            f"its name, for example #{first.pk}."
        )
        picked = apply_all(imported(owner, "category", f"#{second.pk}"), owner)
        mug.refresh_from_db()
        assert (picked.applied, mug.category_id) == (1, second.pk)

    def test_two_parents_of_one_name(self, owner, mug):
        category("Σπίτι")
        category("Σπίτι")

        found = row(owner, "category", "Σπίτι > Κούπες", create_structure=True)

        assert why(found).startswith('Your store has "Σπίτι" more than once')

    def test_two_tags(self, owner, mug):
        first, second = tag("Νέο"), tag("Νέο")

        found = row(owner, "tags", "Νέο")

        assert f"#{first.pk}, #{second.pk}." in why(found)
        apply_all(imported(owner, "tags", f"#{second.pk}"), owner)
        assert mug.tag_ids == [second.pk]

    def test_two_attributes_and_two_values(self, owner, mug):
        first, second = attribute("Χρώμα"), attribute("Χρώμα")
        reds = [value(second, "Κόκκινο"), value(second, "Κόκκινο")]

        assert f"#{first.pk}, #{second.pk}." in why(
            row(owner, "attributes", "Χρώμα: Κόκκινο")
        )
        assert f"#{reds[0].pk}, #{reds[1].pk}." in why(
            row(owner, "attributes", f"#{second.pk}: Κόκκινο")
        )
        apply_all(
            imported(owner, "attributes", f"#{second.pk}: #{reds[1].pk}"),
            owner,
        )
        assert values_of(mug) == {reds[1].pk}

    def test_two_brands_that_differ_in_case_are_told_apart(self, owner, mug):
        Brand.objects.create(name="Acme")
        capitals = Brand.objects.create(name="ACME")

        assert "more than once" in why(row(owner, "brand", "acme"))
        product("cup")
        content = csv_file(["sku", "brand"], ["cup", "Acme"], ["mug", "ACME"])
        apply_all(uploaded(owner, content), owner)
        mug.refresh_from_db()
        assert mug.brand_id == capitals.pk
        assert Product.objects.get(sku="cup").brand.name == "Acme"

    @pytest.mark.parametrize(
        ("column", "cell"),
        [
            ("category", "#999999"),
            ("brand", "#999999"),
            ("tags", "#999999"),
            ("attributes", "#999999: Κόκκινο"),
            ("variant_group", "#999999"),
        ],
    )
    def test_a_number_the_store_does_not_have(self, owner, mug, column, cell):
        found = row(owner, column, cell, create_structure=True)

        assert problems(found) == [(column, "error")]
        assert why(found) == "Your store has no #999999 here."

    def test_a_value_of_another_attribute(self, owner, mug):
        attribute("Χρώμα")
        size = attribute("Μέγεθος")
        medium = value(size, "M")

        assert (
            why(row(owner, "attributes", f"Χρώμα: #{medium.pk}"))
            == f"Your store has no #{medium.pk} here."
        )

    def test_a_number_inside_a_path(self, owner, mug):
        home = category("Σπίτι")

        assert why(row(owner, "category", f"#{home.pk} > Κούπες")).startswith(
            "Write the number of a category by itself"
        )

    def test_a_number_of_another_store(self, owner, mug):
        """Its #1 is not our #1."""
        found = tag("Νέο")
        content = xlsx_file(
            ["sku", "tags"], ["mug", f"#{found.pk}"], store="other"
        )

        [read] = rows_of(uploaded(owner, content))

        assert why(read).startswith("This number is of the store the file")


class TestWhatANameMeans:
    def test_in_the_stores_language_then_in_another(self, owner, mug):
        english = category("Κούπες", en="Mugs")
        greek = category("Mugs", en="Other")

        assert row(owner, "category", "Mugs").changes == {
            "category": [None, "Mugs"]
        }
        apply_all(imported(owner, "category", "Mugs"), owner)
        mug.refresh_from_db()
        assert mug.category_id == greek.pk

        greek.delete()
        apply_all(imported(owner, "category", "Mugs"), owner)
        mug.refresh_from_db()
        assert mug.category_id == english.pk

    def test_a_path_in_the_other_language(self, owner, mug):
        cups = category("Κούπες", category("Σπίτι", en="Home"), en="Mugs")

        apply_all(imported(owner, "category", "Home > Mugs"), owner)

        mug.refresh_from_db()
        assert mug.category_id == cups.pk

    def test_a_brand_in_any_letter_case(self, owner, mug):
        acme = Brand.objects.create(name="Acme Ελλάς")

        this = imported(owner, "brand", "ACME ΕΛΛΆΣ")

        assert names(this) == []
        apply_all(this, owner)
        mug.refresh_from_db()
        assert mug.brand_id == acme.pk

    def test_accents_typed_as_two_characters(self, owner, mug):
        cups = category("Κούπες")

        apply_all(imported(owner, "category", "Κου\u0301πες"), owner)

        mug.refresh_from_db()
        assert mug.category_id == cups.pk

    def test_a_name_that_looks_like_a_number(self, owner, mug):
        odd = tag("#12")

        [cell] = [
            line["tags"] for line in _exported(owner, _with_tags(mug, odd))
        ]

        assert cell == r"\#12"
        mug.tags.all().delete()
        apply_all(imported(owner, "tags", cell), owner)
        assert mug.tag_ids == [odd.pk]

    def test_a_level_without_a_name(self, owner, mug):
        assert why(row(owner, "category", "Σπίτι > ")) == (
            "A level of this path has no name."
        )


def _with_tags(some: Product, *tags: Tag) -> Product:
    for each in tags:
        some.tags.create(tag=each)
    return some


def _exported(owner, *products: Product) -> list[dict[str, Any]]:
    return cells_of(export(owner, list(products)))


class TestANameTheStoreDoesNotHave:
    def test_a_category_is_refused_unless_it_may_be_made(self, owner, mug):
        category("Σπίτι")

        refused = imported(owner, "category", "Σπίτι > Κούπες > Μεγάλες")
        allowed = imported(
            owner, "category", "Σπίτι > Κούπες > Μεγάλες", create_structure=True
        )

        [found] = rows_of(refused)
        assert why(found).startswith('Your store has no "Σπίτι > Κούπες".')
        assert names(refused) == []
        assert names(allowed) == [
            ("CATEGORY", "Σπίτι > Κούπες", 1, ""),
            ("CATEGORY", "Σπίτι > Κούπες > Μεγάλες", 1, ""),
        ]

    def test_one_that_differs_in_an_accent_is_told_not_matched(
        self, owner, mug
    ):
        category("Κούπες")

        refused = row(owner, "category", "ΚΟΥΠΕΣ")
        allowed = imported(owner, "category", "Κουπες", create_structure=True)

        assert why(refused) == (
            'Your store has no "ΚΟΥΠΕΣ", but it has "Κούπες". Look at the '
            "accents and the capital letters."
        )
        assert names(allowed) == [("CATEGORY", "Κουπες", 1, "Κούπες")]

    def test_brands_tags_and_values_may_be_made_and_attributes_not(
        self, owner, mug
    ):
        attribute("Χρώμα", "Κόκκινο")
        content = csv_file(
            ["sku", "brand", "tags", "attributes"],
            ["mug", "Νέα", "α | β", "Χρώμα: Μπλε"],
        )

        this = uploaded(owner, content)
        refused = uploaded(owner, content, create_names=False)

        assert names(this) == [
            ("BRAND", "Νέα", 1, ""),
            ("TAG", "α", 1, ""),
            ("TAG", "β", 1, ""),
            ("VALUE", "Χρώμα: Μπλε", 1, ""),
        ]
        [found] = rows_of(refused)
        assert problems(found) == [
            ("brand", "error"),
            ("tags", "error"),
            ("attributes", "error"),
        ]
        assert why(row(owner, "attributes", "Μέγεθος: M")).startswith(
            'Your store has no "Μέγεθος".'
        )

    def test_each_is_listed_once_with_the_rows_that_can_use_it(
        self, owner, mug
    ):
        for sku in "abc":
            product(sku)

        this = uploaded(
            owner,
            csv_file(
                ["sku", "tags", "price"],
                ["a", "Νεο | Νέο", 5],
                ["b", "Νέο", 5],
                ["c", "Νέο | μόνο εδώ", "abc"],
            ),
        )

        # The row with an error is not applied, so what only it names is not
        # made; and two new names a typing error apart are shown as such.
        assert names(this) == [
            ("TAG", "Νεο", 1, ""),
            ("TAG", "Νέο", 2, "Νεο"),
        ]

    def test_one_new_brand_in_two_letter_cases_is_one(self, owner, mug):
        product("cup")
        this = uploaded(
            owner,
            csv_file(["sku", "brand"], ["mug", "Acme"], ["cup", "ACME"]),
        )

        assert names(this) == [("BRAND", "Acme", 2, "")]
        apply_all(this, owner)
        brand = Brand.objects.get(name__iexact="acme")
        assert set(
            Product.objects.filter(brand=brand).values_list("sku", flat=True)
        ) == {"mug", "cup"}

    @pytest.mark.parametrize(
        ("column", "length"),
        [
            ("brand", 256),
            ("tags", 256),
            ("category", 256),
            ("variant_group", 256),
        ],
    )
    def test_a_name_that_is_too_long(self, owner, mug, column, length):
        found = row(owner, column, "x" * length, create_structure=True)

        assert problems(found) == [(column, "error")]
        assert why(found).startswith("Ensure this value has at most 255")


class TestTagsAreTheWholeSet:
    def test_what_the_cell_leaves_out_goes(self, owner, mug):
        kept, gone, new = tag("α"), tag("β"), tag("γ")
        _with_tags(mug, kept, gone)
        link = mug.tags.get(tag=kept)

        found = row(owner, "tags", "γ | α | α | ")
        apply_all(imported(owner, "tags", "γ | α"), owner)

        assert found.changes == {"tags": ["α | β", "α | γ"]}
        assert set(mug.tag_ids) == {kept.pk, new.pk}
        # What stays is not made again.
        assert mug.tags.get(tag=kept).pk == link.pk

    @pytest.mark.parametrize(
        ("cell", "left"), [("", ["α"]), ("#CLEAR", []), ("α", ["α"])]
    )
    def test_nothing_and_clear(self, owner, mug, cell, left):
        _with_tags(mug, tag("α"))

        this = imported(owner, "tags", cell)
        if left:
            assert (this.to_update, this.unchanged) == (0, 1)
        else:
            apply_all(this, owner)

        assert tags_of(mug) == left


class TestAttributes:
    @pytest.fixture
    def colour(self):
        return attribute("Χρώμα", "Κόκκινο", "Μπλε", "Πράσινο")

    @pytest.fixture
    def size(self):
        return attribute("Μέγεθος", "S", "M")

    def ids(self, of, *texts: str) -> set[int]:
        return set(
            of.values.filter(translations__value__in=texts).values_list(
                "pk", flat=True
            )
        )

    @pytest.fixture
    def red_s(self, mug, colour, size) -> Product:
        for pk in self.ids(colour, "Κόκκινο") | self.ids(size, "S"):
            ProductAttribute.objects.create(product=mug, attribute_value_id=pk)
        return mug

    @pytest.mark.parametrize(
        ("cell", "change", "colours", "sizes"),
        [
            (
                "Χρώμα: Πράσινο | Μπλε",
                ["Χρώμα: Κόκκινο", "Χρώμα: Μπλε | Πράσινο"],
                ["Μπλε", "Πράσινο"],
                ["S"],
            ),
            ("Χρώμα:", ["Χρώμα: Κόκκινο", "Χρώμα: "], [], ["S"]),
            (
                "Μέγεθος: M; Χρώμα: Μπλε; Χρώμα: Κόκκινο",
                [
                    "Χρώμα: Κόκκινο; Μέγεθος: S",
                    "Χρώμα: Κόκκινο | Μπλε; Μέγεθος: M",
                ],
                ["Κόκκινο", "Μπλε"],
                ["M"],
            ),
            ("#CLEAR", ["Χρώμα: Κόκκινο; Μέγεθος: S", None], [], []),
        ],
    )
    def test_the_named_get_these_values_and_the_others_stay(
        self, owner, red_s, colour, size, cell, change, colours, sizes
    ):
        this = imported(owner, "attributes", cell)

        [found] = rows_of(this)
        assert found.changes == {"attributes": change}
        apply_all(this, owner)
        assert values_of(red_s) == self.ids(colour, *colours) | self.ids(
            size, *sizes
        )

    @pytest.mark.parametrize("cell", ["Χρώμα: Κόκκινο", "Μέγεθος: S", ""])
    def test_what_is_so_already(self, owner, red_s, cell):
        assert row(owner, "attributes", cell).action == "UNCHANGED"

    def test_an_attribute_added_meanwhile_is_no_conflict(
        self, owner, red_s, colour
    ):
        this = imported(owner, "attributes", "Χρώμα: Μπλε")
        other = value(attribute("Υλικό"), "Πηλός")
        red_s.product_attributes.create(attribute_value=other)

        this = apply_all(this, owner)

        assert (this.applied, this.partly) == (1, 0)
        assert other.pk in values_of(red_s)


class TestVariantGroups:
    HEAD = ["sku", "variant_group", "variant_group_name_el"]

    def file(self, owner, *lines: list, **choices: Any) -> CatalogueImport:
        return uploaded(owner, csv_file(self.HEAD, *lines), **choices)

    def groups(self) -> dict[str, int | None]:
        return dict(Product.objects.values_list("sku", "variant_group_id"))

    def test_a_new_name_ties_its_rows_to_a_new_group(self, owner):
        for sku in "abc":
            product(sku)

        this = self.file(
            owner, ["a", "κλιπ", "Κλιπ"], ["b", "κλιπ", ""], ["c", "", ""]
        )

        assert this.names.values_list(
            "kind", "name", "rows", "titles"
        ).get() == (
            "GROUP",
            "κλιπ",
            2,
            {"el": [None, "Κλιπ"]},
        )
        this = apply_all(this, owner)
        found = self.groups()
        assert found["a"] == found["b"] is not None
        assert found["c"] is None
        made = Product.objects.get(sku="a").variant_group
        assert made.pk == this.names.get().made_id
        assert made.translations.get().name == "Κλιπ"

    def test_a_name_whose_products_share_a_group_is_that_group(self, owner):
        clips = group("Κλιπ")
        product("a", variant_group=clips)
        product("b")

        this = self.file(
            owner, ["a", "ό,τι να 'ναι", ""], ["b", "ό,τι να 'ναι", ""]
        )

        assert [found.changes for found in rows_of(this)] == [
            {},
            {"variant_group": [None, f"#{clips.pk}"]},
        ]
        assert names(this) == []
        apply_all(this, owner)
        assert self.groups() == {"a": clips.pk, "b": clips.pk}

    def test_products_of_two_groups_under_one_name(self, owner):
        first, second = group("Α"), group("Β")
        product("a", variant_group=first)
        product("b", variant_group=second)
        product("c")

        this = self.file(owner, *([sku, "μαζί", ""] for sku in "abc"))

        assert [problems(found) for found in rows_of(this)] == [
            [("variant_group", "error")]
        ] * 3
        assert f"now: #{first.pk}, #{second.pk}." in why(rows_of(this)[2])
        assert names(this) == []

    def test_a_number_moves_a_product_and_clear_takes_it_out(self, owner):
        first, second = group("Α"), group("Β")
        product("a", variant_group=first)
        product("b", variant_group=first)

        apply_all(
            self.file(
                # The title is the old group's, as it was exported.
                owner,
                ["a", f"#{second.pk}", "Α"],
                ["b", "#CLEAR", "Α"],
            ),
            owner,
        )

        assert self.groups() == {"a": second.pk, "b": None}
        assert second.translations.get(language_code="el").name == "Β"

    def test_one_new_title_among_the_exported_ones_is_the_groups(self, owner):
        clips = group("Κλιπ")
        for sku in "abc":
            product(sku, variant_group=clips)

        this = self.file(
            owner,
            *(
                [sku, f"#{clips.pk}", title]
                for sku, title in zip(
                    "abc", ("Κλιπ", "Κλιπ καλωδίων", "Κλιπ"), strict=True
                )
            ),
        )

        assert (this.to_update, this.unchanged) == (0, 3)
        assert this.names.get().titles == {"el": ["Κλιπ", "Κλιπ καλωδίων"]}
        this = apply_all(this, owner)
        assert this.job.status == "DONE"
        assert this.names.get().state == "CHANGED"
        assert clips.translations.get(language_code="el").name == (
            "Κλιπ καλωδίων"
        )

    def test_two_new_titles_of_one_group(self, owner):
        clips = group("Κλιπ")
        for sku in "abc":
            product(sku, variant_group=clips)

        this = self.file(
            owner, ["a", "", "Χ"], ["b", "", "Ψ"], ["c", "", "Κλιπ"]
        )

        assert [problems(found) for found in rows_of(this)] == [
            [("variant_group_name_el", "error")],
            [("variant_group_name_el", "error")],
            [],
        ]
        assert this.names.count() == 0

    def test_a_title_without_a_group(self, owner):
        product("a")

        [found] = rows_of(self.file(owner, ["a", "", "Κλιπ"]))

        assert why(found).startswith("The product is in no variant group.")

    def test_a_title_someone_gave_meanwhile_stays(self, owner):
        clips = group("Κλιπ")
        product("a", variant_group=clips)
        this = self.file(owner, ["a", "", "Από το αρχείο"])
        named(clips, el="Με το χέρι")

        this = apply_all(this, owner)

        assert this.names.get().state == "LEFT"
        assert clips.translations.get(language_code="el").name == "Με το χέρι"

    def test_another_stores_numbers_only_tie_rows(self, owner):
        ours = group("Δικό μας")
        product("a")
        product("b")
        content = xlsx_file(
            ["sku", "variant_group"],
            ["a", f"#{ours.pk}"],
            ["b", f"#{ours.pk}"],
            store="other",
        )

        apply_all(uploaded(owner, content), owner)

        found = self.groups()
        assert found["a"] == found["b"]
        assert found["a"] not in (None, ours.pk)

    @pytest.mark.parametrize(
        ("cells", "is_variant"),
        [
            (("Χρώμα: Μπλε", "Χρώμα: Κόκκινο"), True),
            (("Χρώμα: Μπλε", "Χρώμα: Μπλε"), False),
            (("Χρώμα: Μπλε", ""), False),
        ],
    )
    def test_a_new_attribute_is_a_choice_when_a_group_differs_by_it(
        self, owner, cells, is_variant
    ):
        product("a")
        product("b")

        this = uploaded(
            owner,
            csv_file(
                ["sku", "variant_group", "attributes"],
                *(
                    [sku, "κλιπ", cell]
                    for sku, cell in zip("ab", cells, strict=True)
                ),
            ),
            create_structure=True,
        )

        assert this.names.get(kind="ATTRIBUTE").is_variant is is_variant
        apply_all(this, owner)
        made = Product.objects.get(sku="a").product_attributes.get()
        assert made.attribute_value.attribute.is_variant is is_variant


class TestHighlights:
    def texts(self, some: Product) -> list[dict[str, str]]:
        return [
            dict(highlight.translations.values_list("language_code", "text"))
            for highlight in ProductHighlight.objects.filter(
                product=some
            ).order_by("sort_order")
        ]

    def file(self, owner, el: str, en: str) -> CatalogueImport:
        return uploaded(
            owner,
            csv_file(
                ["sku", "highlights_el", "highlights_en"], ["mug", el, en]
            ),
        )

    def test_the_nth_of_a_language_is_the_nth_of_the_other(self, owner, mug):
        apply_all(self.file(owner, "α | β | γ", "a |  | c"), owner)

        assert self.texts(mug) == [
            {"el": "α", "en": "a"},
            {"el": "β"},
            {"el": "γ", "en": "c"},
        ]
        again = self.file(owner, "α | β | γ", "a |  | c")
        assert (again.to_update, again.unchanged) == (0, 1)

    def test_one_language_leaves_the_other(self, owner, mug):
        apply_all(self.file(owner, "α | β", "a | b"), owner)
        before = list(
            mug.highlights.order_by("pk").values_list("pk", flat=True)
        )

        apply_all(self.file(owner, "α | νέο", ""), owner)

        assert self.texts(mug) == [
            {"el": "α", "en": "a"},
            {"el": "νέο", "en": "b"},
        ]
        assert before == list(
            mug.highlights.order_by("pk").values_list("pk", flat=True)
        )

    def test_a_place_empty_in_every_language_is_none(self, owner, mug):
        apply_all(self.file(owner, "α |  | γ", "a |  | c"), owner)

        assert self.texts(mug) == [
            {"el": "α", "en": "a"},
            {"el": "γ", "en": "c"},
        ]

    def test_fewer_of_them(self, owner, mug):
        apply_all(self.file(owner, "α | β | γ", "a | b | c"), owner)

        apply_all(self.file(owner, "β", "#CLEAR"), owner)

        assert self.texts(mug) == [{"el": "β"}]
        assert list(mug.highlights.values_list("sort_order", flat=True)) == [0]

    def test_one_that_is_too_long(self, owner, mug):
        found = row(owner, "highlights_el", "x" * 151)

        assert problems(found) == [("highlights_el", "error")]

    def test_an_edit_meanwhile_leaves_every_language_alone(self, owner, mug):
        apply_all(self.file(owner, "α | β", "a | b"), owner)
        this = self.file(owner, "β", "b")
        first = mug.highlights.order_by("sort_order").first()
        named(first, "text", el="με το χέρι")

        this = apply_all(this, owner)

        assert this.partly == 1
        assert self.texts(mug) == [
            {"el": "με το χέρι", "en": "a"},
            {"el": "β", "en": "b"},
        ]

    def test_also_an_edit_of_a_language_the_file_leaves_out(self, owner, mug):
        """The n-th was another highlight when the change was decided on."""
        apply_all(self.file(owner, "α | β", "a | b"), owner)
        this = self.file(owner, "α | νέο", "")
        [found] = rows_of(this)
        assert found.beside == {"highlights_en": "a | b"}
        last = mug.highlights.order_by("sort_order").last()
        named(last, "text", en="by hand")

        this = apply_all(this, owner)

        [found] = rows_of(this)
        assert (found.wrote, found.left) == ([], ["highlights_el"])
        assert self.texts(mug) == [
            {"el": "α", "en": "a"},
            {"el": "β", "en": "by hand"},
        ]


class TestMeanwhile:
    """What changed between the preview and Apply."""

    def test_a_category_someone_chose_by_hand_stays(self, owner, mug):
        category("Α")
        by_hand = category("Β")
        this = imported(owner, "category", "Α")
        Product.objects.filter(pk=mug.pk).update(category=by_hand)

        this = apply_all(this, owner)

        mug.refresh_from_db()
        assert (this.partly, mug.category_id) == (1, by_hand.pk)

    @pytest.mark.parametrize("column", ["tags", "attributes"])
    def test_one_made_and_given_to_it_during_the_chunk_stays(
        self, owner, mug, column
    ):
        """The names are read once for the 200 products of a chunk."""
        product("cup", mpn="")
        colour = attribute("Χρώμα")
        value(colour, "Μπλε")
        tag("νέα")
        cell = {"tags": "νέα", "attributes": "Χρώμα: Μπλε"}[column]
        this = uploaded(
            owner,
            xlsx_file(
                ["sku", "mpn", column], ["cup", "M", cell], ["mug", "M", cell]
            ),
        )
        real, given = imports.save_changes, []

        def and_staff_edit_the_next(product_id, *args, **kwargs):
            saved = real(product_id, *args, **kwargs)
            if not given:
                if column == "tags":
                    given.append(tag("του χεριού"))
                    mug.tags.create(tag=given[0])
                else:
                    given.append(value(colour, "Κόκκινο"))
                    mug.product_attributes.create(attribute_value=given[0])
            return saved

        with mock.patch.object(
            imports, "save_changes", and_staff_edit_the_next
        ):
            this = apply_all(this, owner)

        assert (this.applied, this.partly) == (1, 1)
        held = mug.tag_ids if column == "tags" else values_of(mug)
        assert set(held) == {given[0].pk}
        mug.refresh_from_db()
        assert mug.mpn == "M"

    def test_a_category_that_was_deleted(self, owner, mug):
        home = category("Α")
        this = imported(owner, "category", "Α")
        home.delete()

        this = apply_all(this, owner)

        [found] = rows_of(this)
        assert (found.state, this.failed) == ("FAILED", 1)
        assert why(found) == 'Your store no longer has "Α".'

    def test_the_one_it_had_was_renamed(self, owner, mug):
        old = category("Παλιά")
        category("Νέα")
        Product.objects.filter(pk=mug.pk).update(category=old)
        this = imported(owner, "category", "Νέα")
        named(old, el="Αλλιώς")

        this = apply_all(this, owner)

        assert this.partly == 1


def test_a_category_with_an_offer_moves_the_price_records(
    owner, mug, monkeypatch
):
    """A promotion of the category is a price like any other."""
    monkeypatch.setattr(PromotionEngine, "is_enabled", lambda: True)
    offers = category("Προσφορές")
    promotion = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        target_scope=TargetScope.CATEGORIES,
    )
    promotion.categories.add(offers)
    mug.save()
    mug.refresh_from_db()
    before = mug.effective_price
    spells = ProductPriceSpell.objects.filter(product=mug).count()

    apply_all(imported(owner, "category", "Προσφορές"), owner)

    mug.refresh_from_db()
    assert mug.effective_price < before
    assert ProductPriceSpell.objects.filter(product=mug).count() == spells + 1


def test_one_change_of_them_all_writes_one_history_row(owner, mug):
    category("Α")
    tag("α")
    Brand.objects.create(name="Acme")
    before = mug.history.count()

    apply_all(
        uploaded(
            owner,
            csv_file(
                ["sku", "category", "brand", "tags"], ["mug", "Α", "Acme", "α"]
            ),
        ),
        owner,
    )

    newest = mug.history.first()
    assert mug.history.count() == before + 1
    assert newest.history_change_reason.startswith("catalogue import #")
    assert newest.category_id == ProductCategory.objects.get().pk
