"""``LoyaltyService``'s arithmetic: price basis, points, level, tier,
balance and the redemption price.

Branching rules are pinned with hand-worked cases. The points formula
also gets one property, stated independently of the implementation:
``floor`` never rounds up and never loses a whole point, whatever the
float-to-Decimal path the configured factor takes.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from django.core.exceptions import ValidationError
from hypothesis import given
from hypothesis import strategies as st

from loyalty.enum import PriceBasis, TransactionType
from loyalty.models.tier import LoyaltyTier
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService
from tests.utils.loyalty import loyalty_settings
from user.factories.account import UserAccountFactory


def _product(
    *,
    price="100.00",
    vat="21.60",
    discount="10.00",
    final="111.60",
    coefficient="1.00",
    fixed=0,
):
    product = MagicMock()
    product.price.amount = Decimal(price)
    product.vat_value.amount = Decimal(vat)
    product.vat_percent = Decimal(24)
    product.discount_value.amount = Decimal(discount)
    product.final_price.amount = Decimal(final)
    product.points_coefficient = Decimal(coefficient)
    product.points = fixed
    return product


@pytest.mark.parametrize(
    ("basis", "expected"),
    [
        (PriceBasis.PRICE_EXCL_VAT_NO_DISCOUNT, Decimal("100.00")),
        (PriceBasis.PRICE_EXCL_VAT_WITH_DISCOUNT, Decimal("90.00")),
        (PriceBasis.PRICE_INCL_VAT_NO_DISCOUNT, Decimal("124.00")),
        (PriceBasis.FINAL_PRICE, Decimal("111.60")),
    ],
)
def test_price_basis_selects_its_price_component(basis, expected):
    assert LoyaltyService.get_price_basis_amount(_product(), basis) == expected


_cents = st.decimals(
    min_value=Decimal("0.01"), max_value=Decimal("99999.99"), places=2
)


@given(
    price=_cents,
    coefficient=st.decimals(
        min_value=Decimal("0.00"), max_value=Decimal("99.99"), places=2
    ),
    factor=_cents,
    fixed=st.integers(min_value=0, max_value=10_000),
    quantity=st.integers(min_value=1, max_value=100),
)
def test_item_points_floor_the_exact_product_and_add_fixed_points(
    price, coefficient, factor, fixed, quantity
):
    product = _product(
        price=price, final=price, coefficient=coefficient, fixed=fixed
    )
    # Settings hold floats; the service must not lose precision on them.
    with loyalty_settings(LOYALTY_POINTS_FACTOR=float(factor)):
        rates = LoyaltyService.points_rates()

    points = LoyaltyService.calculate_item_points(product, quantity, rates)

    earned = points - fixed * quantity
    exact = price * factor * coefficient * quantity
    assert 0 <= exact - earned < 1


@pytest.mark.parametrize(
    ("total_xp", "level"), [(0, 1), (999, 1), (1000, 2), (2500, 3)]
)
def test_level_is_one_plus_each_full_step_of_xp(total_xp, level):
    with loyalty_settings(LOYALTY_XP_PER_LEVEL=1000):
        assert (
            LoyaltyService.get_user_level(MagicMock(total_xp=total_xp)) == level
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("level", "tier_level"), [(4, None), (5, 5), (20, 15), (99, 30)]
)
def test_the_tier_is_the_highest_one_the_level_reaches(level, tier_level):
    for required_level in (5, 15, 30):
        LoyaltyTier.objects.create(
            required_level=required_level, points_multiplier=Decimal("1.00")
        )

    tier = LoyaltyTier.objects.get_for_level(level)

    assert (tier and tier.required_level) == tier_level


@pytest.mark.django_db
def test_the_balance_is_the_signed_sum_of_every_transaction():
    user = UserAccountFactory(num_addresses=0)
    for points, kind in (
        (500, TransactionType.EARN),
        (50, TransactionType.BONUS),
        (-200, TransactionType.REDEEM),
        (-30, TransactionType.EXPIRE),
        (-20, TransactionType.ADJUST),
    ):
        PointsTransaction.objects.create(
            user=user, points=points, transaction_type=kind
        )

    assert LoyaltyService.get_user_balance(user) == 300


@pytest.mark.django_db
class TestRedemptionPrice:
    @pytest.fixture
    def member(self):
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user, points=1000, transaction_type=TransactionType.EARN
        )
        return user

    @pytest.mark.parametrize(
        ("points", "ratio", "discount"),
        [
            (500, 100.0, Decimal("5.00")),
            (500, 3.0, Decimal("166.67")),
            # Half a cent rounds up, as a promotion's amount does.
            (103, 200.0, Decimal("0.52")),
            (101, 200.0, Decimal("0.51")),
        ],
    )
    def test_points_buy_their_ratio_worth_to_the_cent(
        self, member, points, ratio, discount
    ):
        """One rounding, here: the quote, the order and the per-line
        discount snapshots all read this figure."""
        with loyalty_settings(LOYALTY_REDEMPTION_RATIO_EUR=ratio):
            price = LoyaltyService.preview_redemption(
                member, points, "EUR", max_discount=Decimal(1000), without=()
            )

        assert price == discount
        assert price.as_tuple().exponent == -2

    def test_points_worth_less_than_a_cent_are_refused(self, member):
        """4 points at 1000 a euro round to 0.00: spending them would buy
        nothing. The refusal is coded and names the fewest that count."""
        with loyalty_settings(LOYALTY_REDEMPTION_RATIO_EUR=1000.0):
            with pytest.raises(ValidationError) as refused:
                LoyaltyService.preview_redemption(
                    member, 4, "EUR", max_discount=Decimal(1000), without=()
                )
            with pytest.raises(ValidationError):
                LoyaltyService.redeem_points(
                    member, 4, "EUR", max_discount=Decimal(1000)
                )
            a_cent = LoyaltyService.preview_redemption(
                member, 5, "EUR", max_discount=Decimal(1000), without=()
            )

        assert refused.value.code == "loyalty_redemption_too_small"
        assert "5" in refused.value.message
        assert a_cent == Decimal("0.01")
        assert LoyaltyService.get_user_balance(member) == 1000

    def test_a_preview_writes_nothing(self, member):
        with loyalty_settings(LOYALTY_REDEMPTION_RATIO_EUR=100.0):
            LoyaltyService.preview_redemption(
                member, 500, "EUR", max_discount=Decimal(1000), without=()
            )

        assert LoyaltyService.get_user_balance(member) == 1000

    def test_the_price_may_not_exceed_the_cap(self, member):
        with (
            loyalty_settings(LOYALTY_REDEMPTION_RATIO_EUR=100.0),
            pytest.raises(ValidationError),
        ):
            LoyaltyService.preview_redemption(
                member, 500, "EUR", max_discount=Decimal("4.99"), without=()
            )
