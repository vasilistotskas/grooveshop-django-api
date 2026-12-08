"""The store the demo accounts' fixtures need before they are seeded."""

from __future__ import annotations

from decimal import Decimal

from djmoney.money import Money

from devtools.demo_account import content as account_content
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from pay_way.models import PayWay
from product.factories.product import ProductFactory
from promotion.enum import BenefitType
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)


def prepare_store():
    """Products, pay ways and the coupon the fixtures need."""

    slugs = {
        slug
        for row in account_content.ORDERS + account_content.WHOLESALE_ORDERS
        for slug, _qty in row.items
    }
    for slug in sorted(slugs):
        # A fixed price: a random one could put the SAVE5 order under the
        # code's minimum, which the seed rightly refuses.
        ProductFactory(
            slug=slug,
            price=Decimal("20.00"),
            discount_percent=Decimal(0),
            stock=100,
            num_images=0,
            num_reviews=0,
        )
    wanted = {
        PaySettlement.ONLINE.value: PayWayFactory.create_online_payment,
        PaySettlement.CARRIER_TERMINAL.value: lambda: PayWayFactory(
            settlement=PaySettlement.CARRIER_TERMINAL.value
        ),
        PaySettlement.COURIER_CASH.value: lambda: (
            PayWayFactory.create_offline_payment(
                settlement=PaySettlement.COURIER_CASH
            )
        ),
    }
    for settlement, make in wanted.items():
        if not PayWay.objects.filter(settlement=settlement).exists():
            make()
    PromotionCodeFactory(
        code="SAVE5",
        promotion=PromotionFactory(
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal("5.00"),
            min_subtotal=Money("25.00", "EUR"),
        ),
    )
