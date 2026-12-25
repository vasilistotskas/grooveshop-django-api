"""Undoing an import: the products and the names it made (cases C and N of
django#1253)."""

from __future__ import annotations

from typing import Any
from unittest import mock

import pytest
from django.core.exceptions import ValidationError

from cart.factories import CartItemFactory
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.inventory.stock import StockManager
from order.models.item import OrderItem
from order.models.stock_log import StockLog
from product.catalogue import undoing
from product.factories.favourite import ProductFavouriteFactory
from product.factories.image import ProductImageFactory
from product.factories.review import ProductReviewFactory
from product.models import (
    Attribute,
    AttributeValue,
    Brand,
    CatalogueImport,
    Product,
    ProductCategory,
    ProductPriceSpell,
    ProductTranslation,
    ProductVariantGroup,
)
from tag.models.tag import Tag
from tests.integration.product.catalogue.store import (
    category,
    group,
    named,
    value,
)
from tests.integration.product.catalogue.test_import_apply import (
    product,
    states,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    rows_of,
    told,
    undo_of,
    undone,
    uploaded,
)
from vat.models import Vat

HEAD = ["sku", "name_el", "price", "vat", "stock"]
CHANGED = "Someone changed it after the import."


@pytest.fixture(autouse=True)
def vat() -> Vat:
    return Vat.objects.get_or_create(value=24)[0]


def names() -> dict[str, list[str]]:
    """Every name of the store, by kind."""

    def texts(model: Any, field: str) -> list[str]:
        return sorted(
            row.safe_translation_getter(field, any_language=True) or ""
            for row in model.objects.all()
        )

    return {
        "brands": sorted(Brand.objects.values_list("name", flat=True)),
        "tags": texts(Tag, "label"),
        "categories": texts(ProductCategory, "name"),
        "attributes": texts(Attribute, "name"),
        "values": texts(AttributeValue, "value"),
        "groups": texts(ProductVariantGroup, "name"),
    }


def made(owner, **choices: Any) -> CatalogueImport:
    """An applied import of a new cup."""
    content = csv_file(HEAD, ["cup", "Φλιτζάνι", 10, 24, 5])
    return apply_all(uploaded(owner, content, **choices), owner)


def cup() -> Product:
    return Product.objects.get(sku="cup")


def ordered(this: Product) -> None:
    OrderItemFactory(product=this, order=OrderFactory(num_order_items=0))


class TestAProductTheImportMade:
    def test_nothing_of_it_is_left(self, owner):
        this = made(owner)
        pk = cup().pk

        undo = undo_of(this, owner)
        assert [(row.action, row.problems) for row in rows_of(undo)] == [
            ("DELETE", [])
        ]
        assert (undo.to_delete, undo.to_update) == (1, 0)
        undo = apply_all(undo, owner)

        assert (undo.deleted, undo.applied, undo.partly) == (1, 0, 0)
        assert undo.job.status == "DONE"
        for rows in (
            Product.objects.filter(pk=pk),
            ProductTranslation.objects.filter(master=pk),
            StockLog.objects.filter(product=pk),
            ProductPriceSpell.objects.filter(product=pk),
        ):
            assert not rows.exists()
        gone = Product.history.model.objects.filter(id=pk).latest("history_id")
        assert (
            gone.history_type,
            gone.history_change_reason,
            gone.history_user_id,
        ) == ("-", f"undo of catalogue import #{this.job_id}", owner.pk)

    def test_the_same_file_makes_it_again_once(self, owner):
        content = csv_file(HEAD, ["cup", "Φλιτζάνι", 10, 24, 5])
        undone(apply_all(uploaded(owner, content), owner), owner)

        again = uploaded(owner, content)
        assert (again.to_create, again.notices) == (1, [])
        apply_all(again, owner)

        assert Product.objects.filter(sku="cup").count() == 1
        assert cup().stock == 5

    def test_the_same_file_is_told_of_while_some_of_it_is_there(self, owner):
        content = csv_file(HEAD, ["cup", "Φλιτζάνι", 10, 24, 5])
        this = apply_all(uploaded(owner, content), owner)
        with mock.patch.object(
            undoing, "why_not_removed", side_effect=[{}, ValidationError("no")]
        ):
            undo = undone(this, owner)
        assert (undo.job.status, undo.failed) == ("DONE", 1)

        [notice] = uploaded(owner, content).notices

        assert notice["text"] == (
            f"The same file was applied already, as {this}."
        )

    @pytest.mark.parametrize("shown", [True, False])
    def test_one_that_was_ordered_is_hidden(self, owner, shown):
        this = made(owner, publish_new=shown)
        ordered(cup())

        undo = undo_of(this, owner)
        [row] = rows_of(undo)
        assert (row.action, row.changes) == (
            ("UPDATE", {"active": [1, 0]}) if shown else ("UNCHANGED", {})
        )
        assert told(row) == [("", "It is in use: Order Items.")]
        if shown:
            undo = apply_all(undo, owner)
            assert (states(undo), undo.applied) == (["APPLIED"], 1)

        assert (cup().active, cup().is_deleted) == (False, False)
        assert OrderItem.objects.filter(product=cup()).count() == 1

    @pytest.mark.parametrize(
        "use",
        [
            ProductReviewFactory,
            ProductFavouriteFactory,
            ProductImageFactory,
            CartItemFactory,
        ],
    )
    def test_so_is_one_that_anything_hangs_on(self, owner, use):
        this = made(owner, publish_new=True)
        use(product=cup())

        undone(this, owner)

        assert cup().active is False

    def test_one_that_someone_edited_is_hidden(self, owner):
        this = made(owner, publish_new=True)
        edited = cup()
        edited.mpn = "by hand"
        edited.save()

        undo = undone(this, owner)

        assert (cup().active, cup().mpn) == (False, "by hand")
        assert told(rows_of(undo)[0]) == [("", CHANGED)]

    def test_one_whose_stock_moved_is_hidden(self, owner):
        this = made(owner, publish_new=True)
        StockManager.set_stock(cup().pk, 9, reason_code="ai_app")

        undone(this, owner)

        assert (cup().active, cup().stock) == (False, 9)

    def test_one_ordered_between_the_preview_and_apply(self, owner):
        undo = undo_of(made(owner, publish_new=True), owner)
        ordered(cup())

        undo = apply_all(undo, owner)

        assert cup().active is False
        assert (states(undo), undo.partly, undo.deleted) == (["PARTLY"], 1, 0)
        assert told(rows_of(undo)[0]) == [
            ("", "It is in use: Order Items. It was hidden instead.")
        ]

    def test_one_deleted_by_hand_stays_so(self, owner):
        this = made(owner)
        cup().delete()

        [row] = rows_of(undo_of(this, owner))

        assert row.action == "UNCHANGED"
        assert cup().is_deleted

    def test_a_row_that_failed_is_not_in_it(self, owner):
        this = uploaded(
            owner,
            csv_file(
                HEAD,
                ["cup", "Φλιτζάνι", 10, 24, 5],
                ["jar", "Βάζο", 10, 24, 5],
            ),
        )
        product("jar")
        this = apply_all(this, owner)
        assert states(this) == ["APPLIED", "FAILED"]

        undone(this, owner)

        assert list(Product.objects.values_list("sku", flat=True)) == ["jar"]


class TestANameTheImportMade:
    HEAD = [
        *HEAD,
        "category",
        "brand",
        "tags",
        "attributes",
        "variant_group",
        "variant_group_name_el",
    ]
    ROW = ["Σπίτι > Κουζίνα", "Μάρκα", "Νέο", "Χρώμα: Μπλε", "g", "Ομάδα"]

    def imported(self, owner) -> CatalogueImport:
        """A new cup and a new pot in names the store does not have."""
        rows = [[sku, sku, 10, 24, 5, *self.ROW] for sku in ("cup", "pot")]
        this = uploaded(
            owner, csv_file(self.HEAD, *rows), create_structure=True
        )
        return apply_all(this, owner)

    @staticmethod
    def stay(undo: CatalogueImport) -> dict[str, str]:
        """The names that are not removed, and why."""
        return dict(undo.names.exclude(stays="").values_list("name", "stays"))

    def test_all_go_with_the_products(self, owner):
        category("Παλιά")
        before = names()
        this = self.imported(owner)
        assert names() != before

        undo = undo_of(this, owner)
        assert self.stay(undo) == {}
        undo = apply_all(undo, owner)

        assert names() == before
        assert set(undo.names.values_list("state", flat=True)) == {"REMOVED"}
        assert undo.names.count() == 7

    def test_one_that_another_product_has_stays(self, owner):
        this = self.imported(owner)
        product(
            "mug",
            brand=Brand.objects.get(name="Μάρκα"),
            category=ProductCategory.objects.get(translations__name="Κουζίνα"),
        )

        undo = undone(this, owner)

        assert self.stay(undo) == {
            "Μάρκα": "It is in use: Products.",
            "Σπίτι > Κουζίνα": "It is in use: Products.",
            "Σπίτι": "It is in use: Product Categories.",
        }
        found = names()
        assert (found["brands"], found["categories"]) == (
            ["Μάρκα"],
            ["Κουζίνα", "Σπίτι"],
        )
        assert "Μπλε" not in found["values"]

    def test_so_do_those_of_a_product_that_is_only_hidden(self, owner):
        this = self.imported(owner)
        before = names()
        ordered(cup())

        undo = undone(this, owner)

        assert names() == before
        assert undo.names.filter(state="LEFT").count() == 7
        assert not Product.objects.filter(sku="pot").exists()

    def test_a_deleted_product_uses_its_names_too(self, owner):
        this = self.imported(owner)
        old = product("mug", brand=Brand.objects.get(name="Μάρκα"))
        old.delete()

        undone(this, owner)

        old.refresh_from_db()
        assert old.brand.name == "Μάρκα"

    def test_what_was_put_under_one_keeps_it(self, owner):
        this = self.imported(owner)
        home = ProductCategory.objects.get(translations__name="Σπίτι")
        category("Μπάνιο", parent=home)
        value(Attribute.objects.get(translations__name="Χρώμα"), "Κόκκινο")

        stay = {
            "Σπίτι": "It is in use: Product Categories.",
            "Χρώμα": "It is in use: Attribute Values.",
        }
        undo = undo_of(this, owner)
        assert self.stay(undo) == stay
        undo = apply_all(undo, owner)

        assert self.stay(undo) == stay
        assert names()["categories"] == ["Μπάνιο", "Σπίτι"]
        assert names()["values"] == ["Κόκκινο"]

    @pytest.mark.parametrize(
        ("name", "edit"),
        [
            ("Μάρκα", lambda: Brand.objects.update(name="ΜΑΡΚΑ")),
            ("Νέο", lambda: named(Tag.objects.get(), "label", en="New")),
            ("Νέο", lambda: Tag.objects.update(active=False)),
            (
                "Σπίτι > Κουζίνα",
                lambda: ProductCategory.objects.filter(
                    translations__name="Κουζίνα"
                ).update(active=True),
            ),
            (
                "Χρώμα",
                lambda: Attribute.objects.update(schema_property="color"),
            ),
            (
                "g",
                lambda: named(ProductVariantGroup.objects.get(), el="Άλλη"),
            ),
        ],
    )
    def test_one_that_someone_edited_stays(self, owner, name, edit):
        this = self.imported(owner)
        edit()

        undo = undone(this, owner)

        assert self.stay(undo)[name] == CHANGED

    @pytest.mark.parametrize("edit", ["parent", "slug"])
    def test_a_category_moved_or_given_another_address_stays(self, owner, edit):
        this = self.imported(owner)
        kitchen = ProductCategory.objects.get(translations__name="Κουζίνα")
        if edit == "parent":
            kitchen.parent = category("Άλλη")
        else:
            kitchen.slug = "by-hand"
        kitchen.save()

        undo = undone(this, owner)

        assert self.stay(undo)["Σπίτι > Κουζίνα"] == CHANGED
        assert ProductCategory.objects.filter(pk=kitchen.pk).exists()

    def test_a_name_whose_place_moved_is_as_it_was_made(self, owner):
        """Every one after a name that goes moves up."""
        content = csv_file(["sku", "tags"], ["mug", "a | b | c"])
        mug = product("mug", num_tags=0)
        mug.tags.all().delete()
        this = apply_all(uploaded(owner, content), owner)

        undo = undone(this, owner)

        assert self.stay(undo) == {}
        assert names()["tags"] == []

    def test_one_that_was_there_is_not_the_imports(self, owner):
        content = csv_file(["sku", "brand"], ["mug", "Μάρκα"])
        product("mug", brand=None)
        this = uploaded(owner, content)
        Brand.objects.create(name="Μάρκα")
        this = apply_all(this, owner)
        assert this.names.get().state == "THERE"

        undo = undone(this, owner)

        assert undo.names.count() == 0
        assert Brand.objects.filter(name="Μάρκα").exists()

    def test_a_name_that_a_changed_product_got_goes(self, owner):
        old = Brand.objects.create(name="Παλιά")
        mug = product("mug", brand=old)
        this = apply_all(
            uploaded(owner, csv_file(["sku", "brand"], ["mug", "Μάρκα"])),
            owner,
        )

        undone(this, owner)

        mug.refresh_from_db()
        assert mug.brand == old
        assert names()["brands"] == ["Παλιά"]

    def test_one_given_to_a_product_after_the_preview_stays(self, owner):
        undo = undo_of(self.imported(owner), owner)
        assert self.stay(undo) == {}
        product("mug", brand=Brand.objects.get(name="Μάρκα"), category=None)

        undo = apply_all(undo, owner)

        assert self.stay(undo) == {"Μάρκα": "It is in use: Products."}
        assert names()["brands"] == ["Μάρκα"]

    @pytest.mark.parametrize("before", ["Παλιά", None])
    def test_a_group_gets_its_title_back(self, owner, before):
        first = group("Μία")
        if before:
            named(first, en=before)
        product("mug", variant_group=first)
        content = csv_file(
            ["sku", "variant_group", "variant_group_name_en"],
            ["mug", f"#{first.pk}", "New"],
        )
        this = apply_all(uploaded(owner, content), owner)

        def titles() -> dict[str, str]:
            return dict(first.translations.values_list("language_code", "name"))

        assert titles() == {"el": "Μία", "en": "New"}

        undo = undo_of(this, owner)
        assert undo.names.get().titles["en"][0] == "New"
        undo = apply_all(undo, owner)

        assert undo.names.get().state == "CHANGED"
        assert titles() == {"el": "Μία", **({"en": before} if before else {})}

    def test_a_title_that_someone_changed_since_stays(self, owner):
        first = group("Μία")
        product("mug", variant_group=first)
        content = csv_file(
            ["sku", "variant_group", "variant_group_name_el"],
            ["mug", f"#{first.pk}", "Νέα"],
        )
        this = apply_all(uploaded(owner, content), owner)
        named(first, el="Με το χέρι")

        assert undo_of(this, owner).names.count() == 0

    def test_a_title_given_back_once_is_not_given_back_again(self, owner):
        """The second undo is for what failed in the first. The new title is
        what someone chose since."""
        first = group("Παλιός")
        product("mug", variant_group=first)
        product("cup")
        content = csv_file(
            ["sku", "variant_group", "variant_group_name_el", "mpn"],
            ["mug", f"#{first.pk}", "Νέος", ""],
            ["cup", "", "", "M"],
        )
        this = apply_all(uploaded(owner, content), owner)
        with mock.patch.object(
            undoing, "save_values", side_effect=ValidationError("no")
        ):
            undo = undone(this, owner)
        assert (undo.failed, undo.names.get().state) == (1, "CHANGED")
        named(first, el="Νέος")

        rest = undone(this, owner)

        assert (rest.failed, rest.names.count()) == (0, 0)
        assert first.translations.get(language_code="el").name == "Νέος"
