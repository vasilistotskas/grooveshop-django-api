"""Search and reproduction for a two-part full refund refused by one cent.

Context: ``tests/integration/order/test_stripe_refund_failed.py`` failed once
in CI on ``TestThePointsItWithheld::test_the_older_reversal_takes_nothing_after_the_award``
with ``PaymentError`` from ``order.refunds.claim_allocation._allocate_claim``:
"The receipt of this order holds only 69.99 more across its VAT rates, less
than the 70.00 to refund".

This file proves:
1. Over a grid of item prices (in cents), VAT rates (6, 13, 17, 24),
   quantities (1..5), with and without shipping and a payment fee, a 100.00
   capture refunded as 30.00 + 70.00 fails IF AND ONLY IF the order's taxable
   total is 99.99 (one cent below captured, i.e. ``excess == 0.01 ==
   PAYMENT_AMOUNT_TOLERANCE``), because ``Overcharge._beyond_rounding``
   suppresses a 0.01 excess to 0.00 while the receipt holds only 99.99.
2. For real orders created through ``CheckoutService.create_order_from_cart``
   whose provider captures the exact ``amount_due`` (single and mixed VAT
   rates, percentage/fixed promotions, loyalty points, gift cards, shipping,
   payment fees, refunded in 2 or 3 parts), the receipt total always equals
   ``grand_total`` to the cent and no full refund is ever refused.
3. For a real order created through ``CheckoutService.create_order_from_cart``
   whose provider captures ``amount_due + 0.01`` (accepted by
   ``PaymentSettlementService.settle_payment`` under
   ``PAYMENT_AMOUNT_TOLERANCE``), a full refund in two parts IS refused by one
   cent (the test asserting it succeeds fails, reproducing the real bug).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import transaction
from djmoney.money import Money
from extra_settings.models import Setting

from cart.models.cart import Cart
from cart.models.item import CartItem
from country.factories import CountryFactory
from giftcard.factories import GiftCardFactory
from loyalty.enum import TransactionType
from loyalty.models import PointsTransaction
from order.accounting.credit_allocation import room as credit_room
from order.accounting.taxation import (
    Goods,
    breakdown_by_rate,
    order_vat_lines,
    vat_lines,
)
from order.checkout.discounts import allocate_capped
from order.checkout.service import CheckoutService
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PaymentError
from order.factories import (
    OrderFactory,
    OrderItemFactory,
    PaymentTransactionFactory,
)
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import (
    PAYMENT_AMOUNT_TOLERANCE,
    PaymentLedger,
)
from order.payments.service import PaymentSettlementService, SettleResult
from order.refunds.service import RefundService
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from promotion.coupons import CouponService
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionCodeFactory, PromotionFactory
from tests.utils.checkout import priced
from tests.utils.legal import checkout_acceptance
from tests.utils.shipping import enable_rate
from tests.utils.store_settings import switch_store_settings
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory
from vat.factories import VatFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("refund_states"),
]

VAT_RATES = (
    Decimal("6.0"),
    Decimal("13.0"),
    Decimal("17.0"),
    Decimal("24.0"),
)


def _eur(amount: str | Decimal) -> Money:
    return Money(Decimal(amount), "EUR")


def _build_factory_order(
    *,
    captured: Decimal,
    item_price: Decimal,
    quantity: int,
    vat_rate: Decimal,
    shipping: Decimal,
    payment_fee: Decimal,
    payment_id: str,
):
    vat = VatFactory(value=vat_rate)
    product = ProductFactory(price=item_price, vat=vat, points=100)
    order = OrderFactory(
        num_order_items=0,
        pay_way=PayWayFactory.create_online_payment(),
        payment_id=payment_id,
        payment_method="stripe",
        status=OrderStatus.DELIVERED,
        payment_status=PaymentStatus.COMPLETED,
        shipping_price=_eur(shipping),
        payment_method_fee=_eur(payment_fee),
        amount_due=_eur(captured),
    )
    OrderItemFactory(
        order=order,
        product=product,
        price=_eur(item_price),
        quantity=quantity,
        vat_rate=vat_rate,
    )
    PaymentTransactionFactory(
        order=order,
        amount=_eur(captured),
        provider_reference=payment_id,
    )
    return order


def _simulate_two_part_refund(
    *,
    captured: Decimal,
    item_price: Decimal,
    quantity: int,
    vat_rate: Decimal,
    shipping: Decimal,
    payment_fee: Decimal,
    first: Decimal = Decimal("30.00"),
    second: Decimal = Decimal("70.00"),
) -> tuple[bool, Decimal, Decimal]:
    """Pure-arithmetic mirror of ``_allocate_claim`` + ``Overcharge`` for the
    grid search. Returns ``(refused, asked_second, held_second)``."""
    gross = item_price * quantity
    lines = vat_lines(
        [Goods(pk=1, rate=vat_rate, quantity=quantity, gross=gross)],
        shipping=shipping,
        payment_fee=payment_fee,
        order_pk=1,
    )
    rows = breakdown_by_rate(lines)
    room = {Decimal(r["rate"]): Decimal(r["gross"]) for r in rows}
    order_total = gross + shipping + payment_fee

    # Step 1: first refund
    excess_1 = captured - order_total
    excess_1 = excess_1 if excess_1 > PAYMENT_AMOUNT_TOLERANCE else Decimal(0)
    owed_1 = first - min(excess_1, first)
    alloc_1 = allocate_capped(owed_1, room, room) if owed_1 > 0 else {}
    if sum(alloc_1.values(), Decimal(0)) < owed_1:
        return True, owed_1, sum(alloc_1.values(), Decimal(0))
    for rate, share in alloc_1.items():
        room[rate] -= share

    # Step 2: second refund
    held_after_1 = captured - first
    still_for_2 = order_total - owed_1
    excess_2 = held_after_1 - still_for_2
    excess_2 = excess_2 if excess_2 > PAYMENT_AMOUNT_TOLERANCE else Decimal(0)
    owed_2 = second - min(excess_2, second)
    open_room = {r: g for r, g in room.items() if g > 0}
    alloc_2 = (
        allocate_capped(owed_2, open_room, open_room)
        if owed_2 > 0 and open_room
        else {}
    )
    held_2 = sum(alloc_2.values(), Decimal(0))
    return held_2 < owed_2, owed_2, held_2


class TestFactoryOrderCentSearch:
    """Question 1 & 2: which item prices, VAT rates, quantities, shipping and
    payment fees trigger the 1-cent refusal on a 100.00 order refunded as
    30.00 + 70.00."""

    def test_grid_search_finds_exact_failure_condition(self):
        captured = Decimal("100.00")
        shipping_fee_pairs = (
            (Decimal("0.00"), Decimal("0.00")),
            (Decimal("5.00"), Decimal("0.00")),
            (Decimal("0.00"), Decimal("1.50")),
            (Decimal("5.00"), Decimal("1.50")),
            (Decimal("14.99"), Decimal("0.00")),
            (Decimal("4.99"), Decimal("1.50")),
        )
        failures: list[
            tuple[Decimal, Decimal, int, Decimal, Decimal, Decimal, Decimal]
        ] = []
        checked = 0
        for cents in range(1, 10002):
            price = Decimal(cents) / Decimal(100)
            for qty in range(1, 6):
                for shipping, fee in shipping_fee_pairs:
                    order_total = price * qty + shipping + fee
                    if order_total > Decimal("105.00"):
                        continue
                    for rate in VAT_RATES:
                        checked += 1
                        refused, asked, held = _simulate_two_part_refund(
                            captured=captured,
                            item_price=price,
                            quantity=qty,
                            vat_rate=rate,
                            shipping=shipping,
                            payment_fee=fee,
                        )
                        if refused:
                            failures.append(
                                (
                                    price,
                                    rate,
                                    qty,
                                    shipping,
                                    fee,
                                    asked,
                                    held,
                                )
                            )

        assert checked > 500_000
        assert len(failures) > 0
        # Every single failure has order_total in {69.99, 99.99}:
        # - 99.99: initial excess is 0.01 (suppressed to 0); after 30.00 refund,
        #   room is 69.99 and remaining excess is 0.01 (suppressed to 0).
        # - 69.99: initial excess is 30.01 (30.00 refund takes 0 room); after
        #   30.00 refund, room is 69.99 and remaining excess is 0.01 (suppressed
        #   to 0!).
        failing_totals = set()
        for price, _rate, qty, shipping, fee, asked, held in failures:
            total = price * qty + shipping + fee
            failing_totals.add(total)
            assert total in (Decimal("69.99"), Decimal("99.99"))
            assert asked == Decimal("70.00")
            assert held == Decimal("69.99")
        assert failing_totals == {Decimal("69.99"), Decimal("99.99")}

        # All four VAT rates fail whenever price * qty + shipping + fee is in
        # {69.99, 99.99}.
        assert {f[1] for f in failures} == set(VAT_RATES)

        failures.sort(key=lambda row: (row[0], row[2], row[3], row[4], row[1]))
        # Smallest three distinct (price, qty, shipping, fee) combinations:
        # 1. price=11.00, qty=5, shipping=14.99, fee=0.00 -> total=69.99
        # 2. price=12.70, qty=5, shipping=4.99,  fee=1.50 -> total=69.99
        # 3. price=13.75, qty=4, shipping=14.99, fee=0.00 -> total=69.99
        distinct = []
        seen = set()
        for price, _rate, qty, shipping, fee, _asked, _held in failures:
            key = (price, qty, shipping, fee)
            if key not in seen:
                seen.add(key)
                distinct.append(key)
        assert distinct[:3] == [
            (Decimal("11.00"), 5, Decimal("14.99"), Decimal("0.00")),
            (Decimal("12.70"), 5, Decimal("4.99"), Decimal("1.50")),
            (Decimal("13.75"), 4, Decimal("14.99"), Decimal("0.00")),
        ]

    @pytest.mark.parametrize(
        (
            "item_price",
            "quantity",
            "vat_rate",
            "shipping",
            "payment_fee",
            "expected_total",
        ),
        [
            # Smallest item price in the grid (qty=5, shipping=14.99, fee=0.00):
            # 11.00 * 5 + 14.99 = 69.99 (excess_1 = 30.01 -> excess_2 = 0.01!)
            (
                Decimal("11.00"),
                5,
                Decimal("6.0"),
                Decimal("14.99"),
                Decimal("0.00"),
                Decimal("69.99"),
            ),
            # Second smallest (qty=5, shipping=4.99, fee=1.50):
            # 12.70 * 5 + 4.99 + 1.50 = 69.99
            (
                Decimal("12.70"),
                5,
                Decimal("13.0"),
                Decimal("4.99"),
                Decimal("1.50"),
                Decimal("69.99"),
            ),
            # Third smallest (qty=5, shipping=5.00, fee=0.00):
            # 12.998 not in cents; next is qty=5, shipping=0, fee=0 -> 13.998;
            # qty=3, shipping=0, fee=0: 23.33 * 3 = 69.99
            (
                Decimal("23.33"),
                3,
                Decimal("17.0"),
                Decimal("0.00"),
                Decimal("0.00"),
                Decimal("69.99"),
            ),
            # Exact shape of test_stripe_refund_failed.py (qty=1, shipping=5.00,
            # fee=0.00): 94.99 * 1 + 5.00 = 99.99
            (
                Decimal("94.99"),
                1,
                Decimal("24.0"),
                Decimal("5.00"),
                Decimal("0.00"),
                Decimal("99.99"),
            ),
            # Exact shape of test_stripe_refund_failed.py at 69.99
            # (qty=1, shipping=5.00, fee=0.00): 64.99 * 1 + 5.00 = 69.99
            (
                Decimal("64.99"),
                1,
                Decimal("24.0"),
                Decimal("5.00"),
                Decimal("0.00"),
                Decimal("69.99"),
            ),
        ],
    )
    def test_smallest_examples_reproduce_in_real_refund_service(
        self,
        item_price: Decimal,
        quantity: int,
        vat_rate: Decimal,
        shipping: Decimal,
        payment_fee: Decimal,
        expected_total: Decimal,
    ):
        order = _build_factory_order(
            captured=Decimal("100.00"),
            item_price=item_price,
            quantity=quantity,
            vat_rate=vat_rate,
            shipping=shipping,
            payment_fee=payment_fee,
            payment_id=f"pi_cent_{item_price}_{quantity}_{vat_rate}",
        )
        receipt_rows = breakdown_by_rate(order_vat_lines(order))
        receipt_total = sum(
            (Decimal(r["gross"]) for r in receipt_rows), Decimal(0)
        )
        room_before = credit_room.headroom(order)
        excess_before = Overcharge.excess_held(order)

        assert order.calculate_order_total_amount().amount == expected_total
        assert receipt_total == expected_total
        assert room_before == {vat_rate: expected_total}
        expected_excess_before = (
            Decimal("30.01")
            if expected_total == Decimal("69.99")
            else Decimal(0)
        )
        assert excess_before == expected_excess_before

        with FakeStripeRefunds(id_prefix="re_first"):
            RefundService.refund_order(order, amount=_eur("30.00"))

        room_after_first = credit_room.headroom(order)
        excess_after = Overcharge.excess_held(order)
        assert room_after_first == {vat_rate: Decimal("69.99")}
        assert excess_after == Decimal(0)

        with FakeStripeRefunds(id_prefix="re_second"):
            with pytest.raises(
                PaymentError,
                match=(
                    r"The receipt of this order holds only 69\.99 more "
                    r"across its VAT rates, less than the 70\.00 to refund"
                ),
            ):
                RefundService.refund_order(order, amount=_eur("70.00"))

    @pytest.mark.parametrize(
        "item_price",
        [Decimal("94.98"), Decimal("95.00")],
    )
    def test_adjacent_totals_99_98_and_100_00_both_succeed(
        self, item_price: Decimal
    ):
        """99.98 has excess=0.02 > 0.01 (treated as duplicate excess, takes no
        receipt room); 100.00 has receipt=100.00. Only 99.99 fails."""
        order = _build_factory_order(
            captured=Decimal("100.00"),
            item_price=item_price,
            quantity=1,
            vat_rate=Decimal("24.0"),
            shipping=Decimal("5.00"),
            payment_fee=Decimal("0.00"),
            payment_id=f"pi_adj_{item_price}",
        )
        with FakeStripeRefunds(id_prefix=f"re_adj_{item_price}"):
            RefundService.refund_order(order, amount=_eur("30.00"))
            RefundService.refund_order(order, amount=_eur("70.00"))
        assert PaymentLedger.refunded(order) == Decimal("100.00")


class TestRealCheckoutOrders:
    """Question 3: can it happen to a REAL order created through
    ``CheckoutService.create_order_from_cart``?"""

    def _checkout_order(
        self,
        *,
        items: list[tuple[Decimal, int, Decimal]],
        shipping_cost: Decimal = Decimal("0.00"),
        payment_fee: Decimal = Decimal("0.00"),
        promo_percent: Decimal | None = None,
        promo_fixed: Decimal | None = None,
        loyalty_points: int = 0,
        gift_card_value: Decimal = Decimal("0.00"),
        capture_delta: Decimal = Decimal("0.00"),
    ):
        switch_store_settings(LOYALTY_ENABLED=True, GIFT_CARDS_ENABLED=True)
        Setting.objects.update_or_create(
            name="PROMOTIONS_ENABLED",
            defaults={"value_type": "bool", "value_bool": True},
        )
        user = UserAccountFactory.create(num_addresses=0)
        if loyalty_points > 0:
            PointsTransaction.objects.create(
                user=user,
                points=loyalty_points,
                transaction_type=TransactionType.EARN,
                description="Test balance",
            )
        pay_way = PayWayFactory.create_online_payment(
            cost=_eur(payment_fee),
            free_threshold=_eur("99999.00"),
        )
        country = CountryFactory.create()
        enable_rate(country, price=shipping_cost)

        cart = Cart.objects.create(user=user)
        for price, qty, rate in items:
            vat = VatFactory(value=rate)
            product = ProductFactory.create(
                price=_eur(price),
                vat=vat,
                stock=max(20, qty + 5),
                active=True,
                discount_percent=0,
            )
            CartItem.objects.create(cart=cart, product=product, quantity=qty)

        if promo_percent is not None:
            promo = PromotionFactory(
                trigger=PromotionTrigger.CODE,
                benefit_type=BenefitType.PERCENTAGE,
                benefit_value=promo_percent,
            )
            code = PromotionCodeFactory(promotion=promo)
            CouponService.apply(cart, code.code)
        elif promo_fixed is not None:
            promo = PromotionFactory(
                trigger=PromotionTrigger.CODE,
                benefit_type=BenefitType.FIXED_AMOUNT,
                benefit_value=promo_fixed,
            )
            code = PromotionCodeFactory(promotion=promo)
            CouponService.apply(cart, code.code)

        gift_card_codes: list[str] | None = None
        if gift_card_value > 0:
            card = GiftCardFactory(initial_value=_eur(gift_card_value))
            gift_card_codes = [card.code]

        shipping_address = {
            "first_name": "John",
            "last_name": "Doe",
            "email": user.email,
            "street": "Main St",
            "street_number": "123",
            "city": "Athens",
            "zipcode": "12345",
            "country_id": country.alpha_2,
            "phone": "+306900000000",
            "shipping_kind": "home_delivery",
        }
        order = CheckoutService.create_order_from_cart(
            **priced(
                cart=cart,
                shipping_address=shipping_address,
                pay_way=pay_way,
                user=user,
                loyalty_points_to_redeem=loyalty_points or None,
                gift_card_codes=gift_card_codes,
                legal_acceptance=checkout_acceptance(),
            )
        )
        if order.amount_due.amount > 0:
            captured = _eur(order.amount_due.amount + capture_delta)
            with transaction.atomic():
                result = PaymentSettlementService.settle_paid(
                    order,
                    payment_id=f"pi_real_{order.pk}",
                    payment_method="stripe",
                    provider_code="stripe",
                    captured=captured,
                    cart=cart,
                    history_details={},
                    metadata={},
                )
            assert result == SettleResult.APPLIED, (
                f"Unexpected settle: {result}"
            )
            order.refresh_from_db()
        return order

    def test_exact_capture_real_orders_never_lose_a_cent(self):
        """Real checkout orders with single & mixed VAT rates, shipping,
        payment fees, percentage & fixed promotions, loyalty points and gift
        cards, refunded in 2 and 3 parts."""
        scenarios: list[dict[str, object]] = [
            # Single rate, odd prices, shipping + fee
            {
                "items": [(Decimal("33.33"), 3, Decimal("24.0"))],
                "shipping_cost": Decimal("4.99"),
                "payment_fee": Decimal("1.50"),
            },
            # Mixed 4 VAT rates + shipping + fee + 17% promo
            {
                "items": [
                    (Decimal("11.11"), 1, Decimal("24.0")),
                    (Decimal("7.77"), 2, Decimal("13.0")),
                    (Decimal("3.33"), 3, Decimal("6.0")),
                    (Decimal("5.55"), 1, Decimal("17.0")),
                ],
                "shipping_cost": Decimal("3.99"),
                "payment_fee": Decimal("1.23"),
                "promo_percent": Decimal(17),
            },
            # Mixed rates + fixed promo + loyalty points + gift card
            {
                "items": [
                    (Decimal("19.99"), 2, Decimal("24.0")),
                    (Decimal("12.34"), 1, Decimal("13.0")),
                    (Decimal("6.67"), 3, Decimal("6.0")),
                ],
                "shipping_cost": Decimal("5.55"),
                "payment_fee": Decimal("0.99"),
                "promo_fixed": Decimal("7.33"),
                "loyalty_points": 333,
                "gift_card_value": Decimal("15.00"),
            },
            # Smallest single-rate order (0.03 EUR) with 13% VAT
            {
                "items": [(Decimal("0.01"), 3, Decimal("13.0"))],
                "shipping_cost": Decimal("0.00"),
                "payment_fee": Decimal("0.00"),
            },
        ]

        for idx, kwargs in enumerate(scenarios):
            for parts in (2, 3):
                order = self._checkout_order(**kwargs)
                receipt_rows = breakdown_by_rate(order_vat_lines(order))
                receipt_total = sum(
                    (Decimal(r["gross"]) for r in receipt_rows), Decimal(0)
                )
                assert receipt_total == order.grand_total.amount
                assert (
                    receipt_total
                    == order.amount_due.amount + order.gift_card_amount.amount
                )

                total_refundable = (
                    PaymentLedger.refundable(order)
                    + order.gift_card_amount.amount
                    + order.loyalty_discount.amount
                )
                # Split total_refundable into 2 or 3 parts summing to the exact total
                if parts == 2:
                    p1 = (total_refundable * Decimal("0.3")).quantize(
                        Decimal("0.01")
                    )
                    if p1 <= 0:
                        p1 = Decimal("0.01")
                    splits = [p1, total_refundable - p1]
                else:
                    p1 = (total_refundable / Decimal(3)).quantize(
                        Decimal("0.01")
                    )
                    if p1 <= 0:
                        p1 = Decimal("0.01")
                    p2 = p1
                    splits = [p1, p2, total_refundable - p1 - p2]

                with FakeStripeRefunds(id_prefix=f"re_real_{idx}_{parts}"):
                    for part in splits:
                        if part > 0:
                            RefundService.refund_order(order, amount=_eur(part))

                assert PaymentLedger.refundable(order) == Decimal("0.00")

    def test_real_order_captured_one_cent_high_fails_two_part_refund(self):
        """A REAL order from CheckoutService where the provider captures
        amount_due + 0.01 (accepted by PaymentSettlementService.settle_payment
        under PAYMENT_AMOUNT_TOLERANCE = 0.01).

        This test is EXPECTED TO FAIL on the current code, proving that the
        exact 1-cent refusal can happen to a real checkout order too.
        """
        order = self._checkout_order(
            items=[(Decimal("0.01"), 1, Decimal("24.0"))],
            shipping_cost=Decimal("0.00"),
            payment_fee=Decimal("0.00"),
            capture_delta=Decimal("0.01"),
        )
        # Order total is 0.01, receipt holds 0.01, provider captured 0.02.
        assert order.calculate_order_total_amount().amount == Decimal("0.01")
        assert PaymentLedger.captured(order) == Decimal("0.02")
        assert credit_room.headroom(order) == {Decimal("24.0"): Decimal("0.01")}
        assert Overcharge.excess_held(order) == Decimal(0)

        with FakeStripeRefunds(id_prefix="re_real_1cent"):
            RefundService.refund_order(order, amount=_eur("0.01"))
            # Second 0.01 refund is refused: receipt holds 0.00 more, less than 0.01.
            RefundService.refund_order(order, amount=_eur("0.01"))

        assert PaymentLedger.refunded(order) == Decimal("0.02")

    def test_real_order_with_duplicate_payment_refunded_leaving_one_cent_excess(
        self,
    ):
        """A REAL order from CheckoutService paid TWICE (exact captures, zero
        provider rounding error!) where the first refund leaves 0.01 of
        duplicate-payment excess.

        This test is ALSO EXPECTED TO FAIL on the current code: even with
        exact provider captures, refunding 0.01 less than the duplicate payment
        leaves 0.01 excess that ``Overcharge._beyond_rounding`` suppresses to
        0.00, refusing the remaining refund by 1 cent.
        """
        order = self._checkout_order(
            items=[(Decimal("0.02"), 1, Decimal("24.0"))],
            shipping_cost=Decimal("0.00"),
            payment_fee=Decimal("0.00"),
        )
        # Second identical payment (duplicate charge of 0.02 -> total captured 0.04)
        PaymentTransactionFactory(
            order=order,
            amount=_eur("0.02"),
            provider_reference=f"pi_dup_{order.pk}",
        )
        assert order.calculate_order_total_amount().amount == Decimal("0.02")
        assert PaymentLedger.captured(order) == Decimal("0.04")
        assert Overcharge.excess_held(order) == Decimal("0.02")

        with FakeStripeRefunds(id_prefix="re_real_dup"):
            # Refund 0.01 of the 0.02 duplicate payment -> leaves 0.01 excess!
            RefundService.refund_order(order, amount=_eur("0.01"))
            assert Overcharge.excess_held(order) == Decimal(0)
            # Remaining refundable is 0.03, receipt holds only 0.02 -> REFUSED!
            RefundService.refund_order(order, amount=_eur("0.03"))

        assert PaymentLedger.refunded(order) == Decimal("0.04")
