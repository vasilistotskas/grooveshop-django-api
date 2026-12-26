"""The price per unit of Directive 98/6/EC and decision 91354/2017 art. 2Δ."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.utils.translation import override

from product.enum.unit import NetQuantityUnit, ReferenceUnit
from product.models.product import Product
from product.pricing.per_unit import price_per_unit


@pytest.mark.parametrize(
    ("price", "quantity", "unit", "amount", "per"),
    [
        ("6.00", "750", "ml", "8.00", "l"),
        ("6.00", "1.5", "l", "4.00", "l"),
        ("2.49", "400", "g", "6.23", "kg"),  # 6.225, half up
        ("5.00", "1", "kg", "5.00", "kg"),
        ("9.90", "2.5", "m", "3.96", "m"),
        ("10.00", "8.25", "m2", "1.21", "m2"),
        ("90.00", "0.5", "m3", "180.00", "m3"),
        ("12.00", "40", "wash", "0.30", "wash"),
        ("4.50", "60", "dose", "0.08", "dose"),  # 0.075, half up
        ("15.00", "60", "piece", "0.25", "piece"),
        ("0.00", "500", "g", "0.00", "kg"),
        ("999999999.99", "0.01", "g", "99999999999000.00", "kg"),
    ],
)
def test_the_price_of_one_reference_unit(price, quantity, unit, amount, per):
    found = price_per_unit(
        Decimal(price), None, quantity=Decimal(quantity), unit=unit
    )

    assert found is not None
    assert (str(found.amount), found.per.value) == (amount, per)
    assert (found.quantity, found.unit.value) == (Decimal(quantity), unit)
    assert (found.prior_amount, found.prior_text) == (None, "")


def test_every_unit_of_a_pack_has_a_reference_unit():
    assert {
        found.per
        for unit in NetQuantityUnit
        if (
            found := price_per_unit(
                Decimal(1), None, quantity=Decimal(1), unit=unit
            )
        )
    } == set(ReferenceUnit)


@pytest.mark.parametrize(
    ("price", "quantity", "unit"),
    [
        ("6.00", None, ""),
        ("6.00", None, "ml"),
        ("6.00", "750", ""),
        # 0.004 a piece: 0,00 € would say that it costs nothing.
        ("4.00", "1000", "piece"),
    ],
)
def test_there_is_none_to_show(price, quantity, unit):
    assert (
        price_per_unit(
            Decimal(price),
            None,
            quantity=None if quantity is None else Decimal(quantity),
            unit=unit,
        )
        is None
    )


def test_a_reduction_has_the_price_per_unit_before_and_after():
    found = price_per_unit(
        Decimal("6.00"), Decimal("7.50"), quantity=Decimal(750), unit="ml"
    )

    assert found is not None
    assert found.prior_amount == Decimal("10.00")
    with override("en"):
        assert (found.text, found.prior_text) == (
            "€8.00 per litre",
            "€10.00 per litre",
        )
    with override("el"):
        assert (found.text, found.prior_text) == (
            "8,00\xa0€ ανά λίτρο",
            "10,00\xa0€ ανά λίτρο",
        )


def test_the_price_shown_before_it_is_recorded_has_one_too(monkeypatch):
    """The storefront shows ``final_price`` while ``effective_price`` is
    null."""
    product = Product(net_quantity=Decimal(500), net_quantity_unit="g")
    monkeypatch.setattr(
        Product, "final_price", property(lambda self: _Amount("3.00"))
    )
    assert product.price_per_unit is not None
    assert product.price_per_unit.amount == Decimal("6.00")

    product.effective_price = Decimal("2.00")
    assert product.price_per_unit.amount == Decimal("4.00")


class _Amount:
    def __init__(self, amount: str) -> None:
        self.amount = Decimal(amount)
