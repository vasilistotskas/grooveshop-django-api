"""An import against the price record: when shoppers could open the product,
and what the preview says of the earlier price."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.utils import timezone

from product.models import Product, ProductCategory, ProductPriceSpell
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import PromotionTrigger, TargetScope
from promotion.factories import PromotionFactory
from tests.integration.product.catalogue.store import category
from tests.integration.product.catalogue.test_import_relations import product
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    problems,
    rows_of,
    undone,
    uploaded,
)
from vat.models import Vat

NO_EARLIER_PRICE = [("discount_percent", "warning")]


@pytest.fixture(autouse=True)
def vat() -> Vat:
    return Vat.objects.get_or_create(value=Decimal("24.0"))[0]


@pytest.fixture
def cup(vat) -> Product:
    """On sale for 100 days, at 12.40 with VAT."""
    cup = product("cup", vat=vat, price=Decimal(10), stock=5, active=True)
    ProductPriceSpell.objects.filter(product=cup).delete()
    ProductPriceSpell.objects.create(
        product=cup,
        price=Decimal("12.40"),
        valid_from=timezone.now() - timedelta(days=100),
        on_sale=True,
    )
    return cup


def hidden_for(cup: Product, days: int, **changes: Any) -> None:
    """Take *cup* off sale, *days* ago in its record: hidden, unless
    *changes* say otherwise."""
    cup.active = False
    for name, value in changes.items():
        setattr(cup, name, value)
    cup.save()
    since = timezone.now() - timedelta(days=days)
    was_shown, hidden = ProductPriceSpell.objects.filter(product=cup).order_by(
        "id"
    )
    ProductPriceSpell.objects.filter(pk=was_shown.pk).update(valid_to=since)
    ProductPriceSpell.objects.filter(pk=hidden.pk).update(valid_from=since)


def preview(owner, *, create_structure: bool = False, **cells: Any):
    return uploaded(
        owner,
        csv_file(["sku", *cells], ["cup", *cells.values()]),
        create_structure=create_structure,
    )


def record(cup: Product) -> list[tuple[Decimal, bool]]:
    return [
        (spell.price.amount, spell.on_sale)
        for spell in ProductPriceSpell.objects.filter(product=cup).order_by(
            "valid_from", "id"
        )
    ]


SHOWN, HIDDEN = (Decimal("12.40"), True), (Decimal("12.40"), False)


def test_hiding_and_showing_are_in_the_record(owner, cup):
    apply_all(preview(owner, active=0, stock=0), owner)
    assert record(cup) == [SHOWN, HIDDEN]

    apply_all(preview(owner, stock=7), owner)
    assert record(cup) == [SHOWN, HIDDEN]

    apply_all(preview(owner, active=1, stock=9), owner)
    assert record(cup) == [SHOWN, HIDDEN, SHOWN]


@pytest.mark.parametrize("publish", [True, False])
def test_a_new_product_is_recorded_as_it_is_made(owner, publish):
    this = uploaded(
        owner,
        csv_file(
            ["sku", "name_el", "price", "vat", "stock"],
            ["new", "Νέο", 10, 24, 3],
        ),
        publish_new=publish,
    )
    apply_all(this, owner)

    # Made with no stock, which the import then sets.
    assert record(Product.objects.get(sku="new")) == (
        [HIDDEN, SHOWN] if publish else [HIDDEN]
    )


@pytest.mark.parametrize(
    ("days", "earlier"), [(10, Decimal("12.40")), (40, None)]
)
@pytest.mark.parametrize("already_reduced", [True, False])
def test_the_preview_of_a_return_says_what_apply_does(
    owner, cup, days, earlier, already_reduced
):
    """Off sale for 30 days, a product has no earlier price when it returns,
    also at the discount it had."""
    cells = {} if already_reduced else {"discount_percent": 20}
    hidden_for(cup, days, discount_percent=20 if already_reduced else 0)

    this = preview(owner, active=1, **cells)

    [found] = rows_of(this)
    assert problems(found) == ([] if earlier else NO_EARLIER_PRICE)
    apply_all(this, owner)
    cup.refresh_from_db()
    assert (cup.effective_price, cup.prior_price) == (Decimal("9.92"), earlier)


@pytest.mark.parametrize(
    "gone", [{"active": False}, {"active": True, "stock": 0}]
)
@pytest.mark.parametrize(("days", "warned"), [(10, False), (40, True)])
def test_a_discount_on_a_product_nobody_can_buy_is_judged_as_if_back_now(
    owner, cup, days, warned, gone
):
    hidden_for(cup, days, **gone)

    [found] = rows_of(preview(owner, discount_percent=20))

    assert problems(found) == (NO_EARLIER_PRICE if warned else [])


def test_hiding_a_reduced_product_warns_of_nothing(owner, cup):
    cup.discount_percent = Decimal(20)
    cup.save()
    ProductPriceSpell.objects.filter(product=cup, valid_to=None).update(
        valid_from=timezone.now() - timedelta(days=100)
    )

    [found] = rows_of(preview(owner, active=0))

    assert problems(found) == []


def test_a_row_that_sells_out_offers_its_new_price_to_nobody(owner, cup):
    apply_all(preview(owner, stock=0, price=5), owner)
    assert record(cup) == [SHOWN, HIDDEN, (Decimal("6.20"), False)]

    apply_all(preview(owner, stock=4, price=8), owner)
    assert record(cup) == [
        SHOWN,
        HIDDEN,
        (Decimal("6.20"), False),
        (Decimal("9.92"), False),
        (Decimal("9.92"), True),
    ]


def test_an_undo_that_restocks_offers_only_the_price_it_gives_back(owner, cup):
    this = apply_all(preview(owner, stock=0, price=5), owner)

    undone(this, owner)

    assert record(cup) == [
        SHOWN,
        HIDDEN,
        (Decimal("6.20"), False),
        HIDDEN,
        SHOWN,
    ]


@pytest.mark.parametrize(
    ("days", "earlier"), [(10, Decimal("12.40")), (40, None)]
)
@pytest.mark.parametrize("already_reduced", [True, False])
def test_the_preview_of_a_restock_says_what_apply_does(
    owner, cup, days, earlier, already_reduced
):
    cells = {} if already_reduced else {"discount_percent": 20}
    hidden_for(
        cup, days, active=True, stock=0, discount_percent=20 * already_reduced
    )

    this = preview(owner, stock=5, **cells)

    [found] = rows_of(this)
    assert problems(found) == ([] if earlier else NO_EARLIER_PRICE)
    apply_all(this, owner)
    cup.refresh_from_db()
    assert (cup.effective_price, cup.prior_price) == (Decimal("9.92"), earlier)


@pytest.fixture
def offers(monkeypatch) -> ProductCategory:
    """A category at half price."""
    monkeypatch.setattr(PromotionEngine, "is_enabled", lambda: True)
    offers = category("Προσφορές")
    promotion = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        target_scope=TargetScope.CATEGORIES,
        benefit_value=Decimal(50),
    )
    promotion.categories.add(offers)
    return offers


@pytest.mark.parametrize("days_hidden", [0, 10])
@pytest.mark.parametrize("moves_to", ["Άλλα", "Νέα", "#CLEAR"])
def test_the_preview_of_a_discount_that_leaves_an_offer(
    owner, cup, offers, moves_to, days_hidden
):
    """Sold at 6.20 in the offer, 9.92 is no reduction."""
    category("Άλλα")
    cup.category = offers
    cup.save()
    ProductPriceSpell.objects.filter(product=cup, valid_to=None).delete()
    ProductPriceSpell.objects.filter(product=cup).update(
        price=Decimal("6.20"), valid_to=None
    )
    # The offer has run since then, with no price on record before it.
    cup.prior_price = None
    cup.reduction_started_at = timezone.now() - timedelta(days=100)
    cup.save(update_fields=["prior_price", "reduction_started_at"])
    cells = {"category": moves_to, "discount_percent": 20}
    if days_hidden:
        hidden_for(cup, days_hidden)
        cells["active"] = 1

    this = preview(owner, create_structure=True, **cells)

    [found] = rows_of(this)
    assert problems(found) == NO_EARLIER_PRICE
    apply_all(this, owner)
    cup.refresh_from_db()
    assert (cup.effective_price, cup.prior_price) == (Decimal("9.92"), None)


@pytest.mark.parametrize("moves_to", ["Προσφορές", "Προσφορές > Νέα > Κι άλλη"])
def test_the_preview_of_a_discount_that_joins_an_offer(
    owner, cup, offers, moves_to
):
    """Sold at 9.00, 9.92 is no reduction but 4.96 is, also in a category
    that the import makes under the one with the offer."""
    ProductPriceSpell.objects.filter(product=cup).update(price=Decimal("9.00"))

    this = preview(
        owner, create_structure=True, category=moves_to, discount_percent=20
    )

    [found] = rows_of(this)
    assert problems(found) == []
    apply_all(this, owner)
    cup.refresh_from_db()
    assert (cup.effective_price, cup.prior_price) == (
        Decimal("4.96"),
        Decimal("9.00"),
    )


@pytest.fixture
def reduced(cup) -> Product:
    """At 20% off since its record began: sold at 9.92,
    with no price before it."""
    cup.discount_percent = Decimal(20)
    cup.save()
    since = timezone.now() - timedelta(days=100)
    ProductPriceSpell.objects.filter(product=cup, valid_to=None).delete()
    ProductPriceSpell.objects.filter(product=cup).update(
        price=Decimal("9.92"), valid_to=None
    )
    Product.objects.filter(pk=cup.pk).update(
        prior_price=None, reduction_started_at=since
    )
    cup.refresh_from_db()
    return cup


@pytest.mark.parametrize("moves_to", ["Άλλα", "Νέα", "#CLEAR"])
def test_a_category_alone_that_ends_an_offer(owner, reduced, offers, moves_to):
    """Sold at 4.96 in the offer, the 9.92 of its own discount is no
    reduction."""
    category("Άλλα")
    Product.objects.filter(pk=reduced.pk).update(
        category=offers, effective_price=Decimal("4.96")
    )
    ProductPriceSpell.objects.update(price=Decimal("4.96"))

    this = preview(owner, create_structure=True, category=moves_to)

    [found] = rows_of(this)
    assert list(found.changes) == ["category"]
    assert problems(found) == NO_EARLIER_PRICE
    apply_all(this, owner)
    reduced.refresh_from_db()
    assert (reduced.effective_price, reduced.prior_price) == (
        Decimal("9.92"),
        None,
    )


@pytest.mark.parametrize("moves_to", ["Προσφορές", "Προσφορές > Νέα"])
def test_a_category_alone_that_begins_an_offer(
    owner, reduced, offers, moves_to
):
    """Sold at 9.92 for 100 days, 4.96 is a reduction of it."""
    this = preview(owner, create_structure=True, category=moves_to)

    [found] = rows_of(this)
    assert list(found.changes) == ["category"]
    assert problems(found) == []
    apply_all(this, owner)
    reduced.refresh_from_db()
    assert (reduced.effective_price, reduced.prior_price) == (
        Decimal("4.96"),
        Decimal("9.92"),
    )


def test_a_category_that_changes_no_price_keeps_the_earlier_one(
    owner, cup, offers
):
    category("Άλλα")
    cup.discount_percent = Decimal(20)
    cup.save()
    assert cup.prior_price == Decimal("12.40")

    this = preview(owner, category="Άλλα")

    [found] = rows_of(this)
    assert problems(found) == []
    apply_all(this, owner)
    cup.refresh_from_db()
    assert (cup.effective_price, cup.prior_price) == (
        Decimal("9.92"),
        Decimal("12.40"),
    )


def test_a_return_in_another_category_has_one_price(owner, cup, offers):
    """The offer of the category it leaves is not a price it was on sale at."""
    category("Άλλα")
    hidden_for(cup, 10)
    cup.category = offers
    cup.save()
    in_offer = Decimal("6.20")
    assert Product.objects.get(pk=cup.pk).effective_price == in_offer

    apply_all(
        preview(owner, active=1, category="Άλλα", discount_percent=20), owner
    )

    cup.refresh_from_db()
    assert (cup.effective_price, cup.prior_price) == (
        Decimal("9.92"),
        Decimal("12.40"),
    )
    assert record(cup) == [
        SHOWN,
        HIDDEN,
        (in_offer, False),
        (Decimal("9.92"), True),
    ]
