"""Undoing an import: the products it changed, their stock, their prices and
what shoppers hear of it (cases U, S and M of django#1253)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.utils import timezone
from djmoney.money import Money

from order.inventory.stock import StockManager
from order.models.stock_log import StockLog
from product.catalogue import imports
from product.catalogue.imports import NotNow
from product.models import (
    Brand,
    Product,
    ProductPriceSpell,
    ProductTranslation,
)
from product.signals import product_back_in_stock, product_price_lowered
from tests.integration.product.catalogue.files import cells_of, export
from tests.integration.product.catalogue.store import (
    attribute,
    category,
    group,
    named,
    tag,
)
from tests.integration.product.catalogue.test_import_apply import (
    file_of,
    line,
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

OTHER_TEXTS = "The name stays, as the product has other texts in this language."
SOLD_MORE = (
    "7 more were sold than there were before the import, so the stock "
    "becomes 0."
)
SINCE = "Someone changed this after the import, so it stays as it is."


@pytest.fixture
def mug() -> Product:
    return product("mug")


def now(of: Product) -> Product:
    return Product.objects.get(pk=of.pk)


def changed(owner, **cells: Any):
    """An applied import that gives the mug *cells*."""
    content = csv_file(["sku", *cells], ["mug", *cells.values()])
    return apply_all(uploaded(owner, content, create_structure=True), owner)


class TestAProductTheImportChanged:
    def test_every_column_is_as_before(self, owner):
        """The file of the product says so, and the texts of a language it
        did not have are gone with the language."""
        for name in ("Παλιό", "Νέο"):
            category(name)
            tag(name)
            Brand.objects.create(name=name)
        colour = attribute("Χρώμα", "Κόκκινο", "Μπλε")
        first, second = group("Μία"), group("Άλλη")
        Vat.objects.get_or_create(value=Decimal(13))
        vat = Vat.objects.get_or_create(value=Decimal(24))[0]
        mug = product(
            "mug",
            vat=vat,
            brand=Brand.objects.get(name="Παλιό"),
            variant_group=first,
            num_tags=0,
            translations=[],
        )
        mug.translations.all().delete()
        mug.product_attributes.all().delete()
        mug.highlights.all().delete()
        named(now(mug), el="Κούπα")
        apply_all(
            uploaded(
                owner,
                csv_file(
                    ["sku", "category", "tags", "attributes", "highlights_el"],
                    ["mug", "Παλιό", "Παλιό", "Χρώμα: Κόκκινο", "ένα | δύο"],
                ),
            ),
            owner,
        )
        [before] = cells_of(export(owner, [now(mug)]))

        this = changed(
            owner,
            external_reference="R-1",
            slug="allo",
            price="7.5",
            discount_percent=10,
            vat=13,
            stock=3,
            low_stock_threshold=4,
            active=0 if mug.active else 1,
            gtin="4006381333931",
            mpn="M",
            weight_kg="1.5",
            length_cm=3,
            width_cm=4,
            height_cm=5,
            net_quantity=750,
            net_quantity_unit="ml",
            category="Νέο",
            brand="Νέο",
            tags="Νέο | Και άλλο",
            attributes="Χρώμα: Μπλε; Υλικό: Γυαλί",
            variant_group=f"#{second.pk}",
            highlights_el="άλλο",
            highlights_en="other",
            name_el="Άλλη κούπα",
            description_el="<p>Κείμενο</p>",
            name_en="Cup",
            description_en="<p>Text</p>",
            seo_title_en="Title",
        )
        assert states(this) == ["APPLIED"]
        [between] = cells_of(export(owner, [now(mug)]))
        assert {
            key for key in before if before[key] == between[key]
        }.isdisjoint(rows_of(this)[0].changes)

        undo = undone(this, owner)

        assert states(undo) == ["APPLIED"]
        assert undo.job.status == "DONE"
        [after] = cells_of(export(owner, [now(mug)]))
        assert after == before
        assert not ProductTranslation.objects.filter(
            master=mug, language_code="en"
        ).exists()
        assert list(colour.values.values_list("active", flat=True)) == [
            True,
            True,
        ]

    def test_the_preview_changes_nothing(self, owner, mug):
        this = changed(owner, price=5, stock=3)

        undo = undo_of(this, owner)

        assert (now(mug).price.amount, now(mug).stock) == (5, 3)
        assert undo.job.status == "REVIEW"
        [row] = rows_of(undo)
        assert (row.number, row.code, row.action) == (2, "mug", "UPDATE")
        assert row.changes == {"price": ["5", "10"], "stock": [3, 8]}
        assert (undo.to_update, undo.to_delete, undo.is_busy) == (1, 0, False)

    def test_what_someone_changed_since_stays_and_is_said(self, owner, mug):
        name = mug.translations.get(language_code="el").name
        this = changed(owner, mpn="M", name_el="Άλλο")
        edited = now(mug)
        edited.mpn = "by hand"
        edited.save()

        undo = undo_of(this, owner)
        [row] = rows_of(undo)
        assert list(row.changes) == ["name_el"]
        assert told(row) == [("mpn", SINCE)]
        undo = apply_all(undo, owner)

        assert states(undo) == ["APPLIED"]
        assert now(mug).mpn == "by hand"
        assert mug.translations.get(language_code="el").name == name

    def test_what_someone_set_back_already_is_no_conflict(self, owner, mug):
        this = changed(owner, mpn="M")
        edited = now(mug)
        edited.mpn = ""
        edited.save()

        undo = undo_of(this, owner)

        [row] = rows_of(undo)
        assert (row.action, row.problems) == ("UNCHANGED", [])
        with pytest.raises(NotNow, match="There is nothing to change"):
            apply_all(undo, owner)

    @pytest.mark.parametrize(
        ("cells", "field", "by_hand"),
        [
            ({"price": 30}, "discount_percent", 50),
            ({"price": 30, "discount_percent": 20}, "price", 12),
            ({"discount_percent": 20}, "price", 12),
        ],
    )
    def test_a_price_stays_with_its_discount(
        self, owner, mug, cells, field, by_hand
    ):
        this = changed(owner, **cells, mpn="M")
        edited = now(mug)
        setattr(edited, field, by_hand)
        edited.save()

        undo = undone(this, owner)

        expected = {"price": 10, "discount_percent": 0, **cells, field: by_hand}
        found = now(mug)
        assert (found.price.amount, found.discount_percent) == (
            expected["price"],
            expected["discount_percent"],
        )
        assert found.mpn == ""
        assert {column for column, _text in told(rows_of(undo)[0])} == {*cells}

    def test_highlights_stay_in_every_language_together(self, owner, mug):
        mug.highlights.all().delete()
        this = changed(owner, highlights_el="ένα", highlights_en="one", mpn="M")
        [only] = now(mug).highlights.all()
        named(only, "text", en="by hand")

        undone(this, owner)

        [found] = cells_of(export(owner, [now(mug)]))
        assert (found["highlights_el"], found["highlights_en"]) == (
            "ένα",
            "by hand",
        )
        assert now(mug).mpn == ""

    def test_a_brand_deleted_since_does_not_hold_the_rest(self, owner):
        old = Brand.objects.create(name="Old")
        new = Brand.objects.create(name="New")
        mug = product("mug", brand=old)
        this = changed(owner, brand="New", price=5)
        old.delete()

        undo = undone(this, owner)

        assert (now(mug).brand, now(mug).price.amount) == (new, 10)
        assert told(rows_of(undo)[0]) == [
            (
                "brand",
                "What was here before the import is no longer in your store.",
            )
        ]

    def test_a_brand_renamed_since_is_the_same_brand(self, owner):
        old = Brand.objects.create(name="Old")
        Brand.objects.create(name="New")
        mug = product("mug", brand=old)
        this = changed(owner, brand="New")
        old.name = "Older"
        old.save()

        undone(this, owner)

        assert now(mug).brand == old

    @pytest.mark.parametrize("column", ["brand", "tags", "category"])
    def test_what_the_import_gave_renamed_since_is_still_that(
        self, owner, column
    ):
        """The product was not touched: only the name of its brand was."""
        mug = product("mug", brand=None, category=None, num_tags=0)
        mug.tags.all().delete()
        given = {
            "brand": Brand.objects.create(name="New"),
            "tags": tag("New"),
            "category": category("New"),
        }[column]
        this = changed(owner, **{column: "New"})
        if column == "brand":
            Brand.objects.update(name="Newer")
        else:
            named(given, "label" if column == "tags" else "name", el="Newer")

        undo = undone(this, owner)

        assert states(undo) == ["APPLIED"]
        found = now(mug)
        assert (found.brand, found.category, found.tags.count()) == (
            None,
            None,
            0,
        )

    @pytest.mark.parametrize("key", ["slug", "external_reference"])
    def test_an_address_another_product_took_since_stays(self, owner, key):
        mug = product("mug", **{key: "mine"})
        this = changed(owner, **{key: "other"}, price=5)
        product("new", **{key: "mine"})

        undo = undone(this, owner)

        assert getattr(now(mug), key) == "other"
        assert now(mug).price.amount == 10
        assert told(rows_of(undo)[0]) == [
            (key, "Another product has the value from before now.")
        ]

    def test_a_name_stays_with_the_texts_someone_wrote_beside_it(
        self, owner, mug
    ):
        mug.translations.filter(language_code="en").delete()
        this = changed(owner, name_en="Cup", seo_title_en="Title")
        text = ProductTranslation.objects.get(master=mug, language_code="en")
        text.description = "<p>by hand</p>"
        text.save()

        undo = undone(this, owner)

        text.refresh_from_db()
        assert (text.name, text.seo_title, text.description) == (
            "Cup",
            "",
            "<p>by hand</p>",
        )
        assert told(rows_of(undo)[0]) == [
            (
                "name_en",
                OTHER_TEXTS,
            )
        ]

    def test_identifiers_do_not_contradict_each_other(self, owner):
        mug = product("mug", gtin="", has_no_identifiers=True)
        this = changed(owner, no_identifiers=0, price=5)
        edited = now(mug)
        edited.mpn = "by hand"
        edited.save()

        undone(this, owner)

        found = now(mug)
        assert (found.has_no_identifiers, found.mpn) == (False, "by hand")
        assert found.price.amount == 10

    def test_a_quantity_goes_back_with_its_unit_or_not_at_all(self, owner):
        mug = product("mug")
        this = changed(owner, net_quantity=750, net_quantity_unit="ml", price=5)
        edited = now(mug)
        assert (edited.net_quantity, edited.net_quantity_unit) == (750, "ml")
        edited.net_quantity_unit = "g"
        edited.save()

        undone(this, owner)

        found = now(mug)
        assert (found.net_quantity, found.net_quantity_unit) == (750, "g")
        assert found.price.amount == 10

    def test_a_quantity_the_import_gave_is_taken_back(self, owner):
        mug = product("mug")
        this = changed(owner, net_quantity=750, net_quantity_unit="ml")

        undone(this, owner)

        found = now(mug)
        assert (found.net_quantity, found.net_quantity_unit) == (None, "")

    def test_a_product_deleted_since(self, owner, mug):
        this = changed(owner, mpn="M")
        now(mug).delete()

        [row] = rows_of(undo_of(this, owner))

        assert row.action == "UNCHANGED"
        assert told(row) == [("", "The product was deleted after the import.")]

    def test_an_edit_between_the_preview_and_apply(self, owner, mug):
        undo = undo_of(changed(owner, mpn="M", price=5), owner)
        edited = now(mug)
        edited.mpn = "by hand"
        edited.save()

        undo = apply_all(undo, owner)

        assert (now(mug).mpn, now(mug).price.amount) == ("by hand", 10)
        [row] = rows_of(undo)
        assert (row.state, row.wrote, row.left) == (
            "PARTLY",
            ["price"],
            ["mpn"],
        )

    def test_a_column_that_was_to_stay_stays(self, owner, mug):
        """Only what the page showed changes."""
        this = changed(owner, mpn="M", price=5)
        edited = now(mug)
        edited.mpn = "by hand"
        edited.save()
        undo = undo_of(this, owner)
        edited.mpn = "M"
        edited.save()

        apply_all(undo, owner)

        assert (now(mug).mpn, now(mug).price.amount) == ("M", 10)

    def test_what_the_import_left_is_not_in_it(self, owner, mug):
        this = uploaded(owner, file_of(line("mug", mpn="M", price=5)))
        mug.mpn = "by hand"
        mug.save()
        this = apply_all(this, owner)
        assert states(this) == ["PARTLY"]

        undo = undo_of(this, owner)

        assert list(rows_of(undo)[0].changes) == ["price"]

    def test_the_history_says_what_and_who(self, owner, mug):
        this = changed(owner, mpn="M")

        undone(this, owner)

        newest = mug.history.first()
        assert newest.history_change_reason == (
            f"undo of catalogue import #{this.job_id}"
        )
        assert newest.history_user_id == owner.pk


class TestItsStock:
    @pytest.mark.parametrize(
        ("to", "moved", "after"),
        [(20, 0, 8), (20, -3, 5), (0, 2, 10), (20, -15, 0)],
    )
    def test_goes_back_by_what_the_import_added(
        self, owner, mug, to, moved, after
    ):
        this = changed(owner, stock=to)
        if moved:
            StockManager.adjust_stock(now(mug), moved, reason="an order")

        undo = undone(this, owner)

        assert now(mug).stock == after
        newest = StockLog.objects.order_by("-pk")[0]
        assert (newest.reason_code, newest.stock_after) == (
            "catalogue_undo",
            after,
        )
        assert newest.quantity_delta == after - (to + moved)
        assert newest.performed_by_staff_id == owner.pk
        assert (
            StockLog.objects.filter(reason_code="catalogue_undo").count() == 1
        )
        assert told(rows_of(undo)[0]) == (
            [
                (
                    "stock",
                    SOLD_MORE,
                )
            ]
            if after == 0
            else []
        )

    @pytest.mark.parametrize("code", ["manual_adjustment", "ai_app"])
    def test_stays_when_someone_set_it_since(self, owner, mug, code):
        this = changed(owner, stock=20)
        StockManager.set_stock(mug.pk, 50, reason_code=code)

        undo = undo_of(this, owner)

        [row] = rows_of(undo)
        assert (row.action, row.changes) == ("UNCHANGED", {})
        assert told(row) == [
            ("stock", "The stock was set again after the import, so it stays.")
        ]

    def test_stays_after_a_second_import_until_that_is_undone(self, owner, mug):
        first = changed(owner, stock=20)
        second = changed(owner, stock=30)
        assert rows_of(undo_of(first, owner))[0].changes == {}

        undone(second, owner)
        assert now(mug).stock == 20
        undone(first, owner)

        assert now(mug).stock == 8

    def test_a_sale_between_the_preview_and_apply_is_counted(self, owner, mug):
        undo = undo_of(changed(owner, stock=20), owner)
        StockManager.adjust_stock(now(mug), -3, reason="an order")

        apply_all(undo, owner)

        assert now(mug).stock == 5

    def test_a_count_between_the_preview_and_apply_stays(self, owner, mug):
        undo = undo_of(changed(owner, stock=20), owner)
        StockManager.set_stock(mug.pk, 50, reason_code="manual_adjustment")

        undo = apply_all(undo, owner)

        assert (now(mug).stock, states(undo)) == (50, ["PARTLY"])

    def test_two_undos_of_one_import_take_it_back_once(self, owner, mug):
        this = changed(owner, stock=20)
        first, second = undo_of(this, owner), undo_of(this, owner)

        apply_all(first, owner)
        StockManager.adjust_stock(now(mug), 5, reason="an order")
        second = apply_all(second, owner)

        assert (now(mug).stock, states(second)) == (13, ["APPLIED"])


class TestMoney:
    @pytest.fixture
    def heard(self):
        """What shoppers are told, in order."""
        heard: list[tuple[str, Any]] = []

        def lower(sender, instance, new_price, **kwargs) -> None:
            heard.append(("price", new_price))

        def back(sender, instance, **kwargs) -> None:
            heard.append(("stock", instance.stock))

        product_price_lowered.connect(lower, weak=False)
        product_back_in_stock.connect(back, weak=False)
        yield heard
        product_price_lowered.disconnect(lower)
        product_back_in_stock.disconnect(back)

    @pytest.mark.parametrize(
        "cells", [{"price": 30}, {"stock": 0}, {"active": 0}]
    )
    def test_shoppers_hear_nothing_of_it(self, owner, heard, cells):
        mug = product("mug", active=True)
        this = changed(owner, **cells)
        heard.clear()

        undone(this, owner)

        found = now(mug)
        assert (found.price.amount, found.stock, found.active) == (10, 8, True)
        assert heard == []

    def test_the_next_cut_by_hand_is_told(self, owner, heard):
        mug = product(
            "mug",
            active=True,
            vat=Vat.objects.get_or_create(value=Decimal(24))[0],
        )
        undone(changed(owner, price=30), owner)
        heard.clear()

        edited = now(mug)
        edited.price = Money(Decimal(5), "EUR")
        edited.save()

        assert heard == [("price", Decimal("6.20"))]

    def test_the_days_of_the_wrong_price_stay_in_the_records(self, owner):
        mug = product(
            "mug", vat=Vat.objects.get_or_create(value=Decimal(24))[0]
        )
        ProductPriceSpell.objects.update(
            valid_from=timezone.now() - timedelta(days=60)
        )

        undone(changed(owner, price=5), owner)

        spells = ProductPriceSpell.objects.filter(product=mug).order_by("pk")
        assert [
            (spell.price.amount, spell.valid_to is None) for spell in spells
        ] == [
            (Decimal("12.40"), False),
            (Decimal("6.20"), False),
            (Decimal("12.40"), True),
        ]
        assert now(mug).effective_price == Decimal("12.40")

    def test_cost_prices_go_back_by_who_may_see_them(self, owner):
        mug = product("mug", cost_price=4)
        this = apply_all(
            uploaded(
                owner,
                csv_file(["sku", "cost_price"], ["mug", 3]),
                may_set_cost=True,
            ),
            owner,
        )
        undo = undo_of(this, owner)
        assert undo.job.with_cost_price is True

        with pytest.raises(NotNow, match="only an owner can apply"):
            imports.start_applying(
                undo.job_id, owner, skip_errors=False, may_set_cost=False
            )

        apply_all(undo, owner)
        cost_price = now(mug).cost_price
        assert cost_price is not None
        assert cost_price.amount == 4
