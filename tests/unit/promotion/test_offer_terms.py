"""What ``OfferPeriod.terms`` holds, held against ``Promotion``.

The rows outlive the release that wrote them, and the price records are
worked out from them. So a term cannot be added, renamed or dropped without a
migration of the rows there are, and a new field of ``Promotion`` has to be
one or the other.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from djmoney.money import Money

from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.models import OfferPeriod, Promotion
from promotion.offer_periods import _promotion_of, _terms_of

#: As the rows have them. Change it together with a migration of the rows.
KEPT = {
    "benefit_type": "PERCENTAGE",
    "benefit_value": "20.00",
    "categories": [],
    "exclude_discounted_products": True,
    "excluded_categories": [7],
    "excluded_products": [5],
    "is_shown": False,
    "max_discount_amount": "3.00",
    "min_quantity": 1,
    "min_subtotal": None,
    "priority": 2,
    "products": [3, 4],
    "stackable": True,
    "target_scope": "PRODUCTS",
    "trigger": "CODE",
}

#: Fields no price depends on, or that decide whether it is offered at all
#: (``promotion.offers.load_offered_promotions``) and so whether it has a row.
NOT_A_TERM = {
    "id",
    "uuid",
    "created_at",
    "updated_at",
    # Whether it is offered.
    "is_active",
    "first_order_only",
    "usage_limit_total",
    "usage_limit_per_customer",
    # A deal on a basket is no price of one piece.
    "buy_quantity",
    "get_quantity",
    "get_discount_percent",
    "get_products",
    # Always the store's.
    "max_discount_amount_currency",
    "min_subtotal_currency",
}
#: Columns of the row itself.
WINDOW = {"starts_at", "ends_at"}


@pytest.fixture
def promotion() -> Promotion:
    promotion = Promotion(
        pk=1,
        trigger=PromotionTrigger.CODE,
        target_scope=TargetScope.PRODUCTS,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal("20.00"),
        max_discount_amount=Money("3.00", "EUR"),
        min_quantity=1,
        exclude_discounted_products=True,
        stackable=True,
        priority=2,
    )
    promotion.is_shown = False
    promotion._included_product_ids = {4, 3}
    promotion._included_category_ids = {9}
    promotion._excluded_product_ids = {5}
    promotion._excluded_category_ids = {7}
    return promotion


def test_the_rows_there_are_can_be_read(promotion):
    assert _terms_of(promotion) == KEPT
    assert _terms_of(
        _promotion_of(OfferPeriod(promotion_id=1, terms=KEPT))
    ) == (KEPT)


def test_every_field_of_a_promotion_is_a_term_or_is_not():
    fields = {
        field.name
        for field in (
            *Promotion._meta.concrete_fields,
            *Promotion._meta.many_to_many,
        )
    }

    assert fields == (KEPT.keys() - {"is_shown"}) | NOT_A_TERM | WINDOW
