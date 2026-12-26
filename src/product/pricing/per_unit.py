"""The price of one kilogram, litre, metre, wash, dose or piece of a product.

Directive 98/6/EC and the Greek decision 91354/2017 (art. 2Δ) ask for it
wherever a price is offered; ``docs/price-per-unit.md`` quotes them. It is
always worked out from the price it stands beside, never stored or typed.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from product.enum.unit import NetQuantityUnit, ReferenceUnit

_CENT = Decimal("0.01")

#: For each unit of a pack, the unit its price is shown for and how many of
#: the pack's units make one. The law names the kilogram and the litre and
#: no part of them, so there is no price per 100 g.
_REFERENCE = {
    NetQuantityUnit.GRAM: (ReferenceUnit.KILOGRAM, 1000),
    NetQuantityUnit.KILOGRAM: (ReferenceUnit.KILOGRAM, 1),
    NetQuantityUnit.MILLILITRE: (ReferenceUnit.LITRE, 1000),
    NetQuantityUnit.LITRE: (ReferenceUnit.LITRE, 1),
    NetQuantityUnit.METRE: (ReferenceUnit.METRE, 1),
    NetQuantityUnit.SQUARE_METRE: (ReferenceUnit.SQUARE_METRE, 1),
    NetQuantityUnit.CUBIC_METRE: (ReferenceUnit.CUBIC_METRE, 1),
    NetQuantityUnit.WASH: (ReferenceUnit.WASH, 1),
    NetQuantityUnit.DOSE: (ReferenceUnit.DOSE, 1),
    NetQuantityUnit.PIECE: (ReferenceUnit.PIECE, 1),
}

_SAID = {
    ReferenceUnit.KILOGRAM: _("%(price)s per kilogram"),
    ReferenceUnit.LITRE: _("%(price)s per litre"),
    ReferenceUnit.METRE: _("%(price)s per metre"),
    ReferenceUnit.SQUARE_METRE: _("%(price)s per square metre"),
    ReferenceUnit.CUBIC_METRE: _("%(price)s per cubic metre"),
    ReferenceUnit.WASH: _("%(price)s per wash"),
    ReferenceUnit.DOSE: _("%(price)s per dose"),
    ReferenceUnit.PIECE: _("%(price)s per piece"),
}


@dataclass(frozen=True, slots=True)
class PricePerUnit:
    amount: Decimal
    #: The same of the earlier price, where one stands beside the price: an
    #: announced reduction names both (decision 91354/2017, art. 78 par. 2).
    prior_amount: Decimal | None
    per: ReferenceUnit
    #: What the pack holds, as the store wrote it.
    quantity: Decimal
    unit: NetQuantityUnit

    @property
    def text(self) -> str:
        """``8,67 € ανά λίτρο``, in the active language."""
        return self.said(str(Money(self.amount, settings.DEFAULT_CURRENCY)))

    @property
    def prior_text(self) -> str:
        """The same of the earlier price; empty without one."""
        if self.prior_amount is None:
            return ""
        return self.said(
            str(Money(self.prior_amount, settings.DEFAULT_CURRENCY))
        )

    def said(self, price: str) -> str:
        """*price*, written as the page writes money, with its unit."""
        return str(_SAID[self.per]) % {"price": price}


def price_per_unit(
    price: Decimal,
    prior_price: Decimal | None,
    *,
    quantity: Decimal | None,
    unit: str,
) -> PricePerUnit | None:
    """What *price*, with VAT, comes to for one reference unit of a pack that
    holds *quantity* of *unit*, to the cent.

    ``None`` for a product without a net quantity, and where the price of one
    unit is under half a cent: the law has it written with two decimals, and
    0,00 € would say that it costs nothing.
    """
    if quantity is None or not unit:
        return None
    written = NetQuantityUnit(unit)
    per, units = _REFERENCE[written]

    def of_one(amount: Decimal) -> Decimal:
        return (amount * units / quantity).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )

    amount = of_one(price)
    if price and not amount:
        return None
    return PricePerUnit(
        amount=amount,
        prior_amount=None if prior_price is None else of_one(prior_price),
        per=per,
        quantity=quantity,
        unit=written,
    )
