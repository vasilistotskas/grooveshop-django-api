"""An order created with ``expectedTotal`` exists only at that total (#635),
whatever the deductions of its cart.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from djmoney.money import Money
from rest_framework import status

from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction
from loyalty.enum import TransactionType
from loyalty.factories.transaction import PointsTransactionFactory
from loyalty.services import LoyaltyService
from order.checkout.quote_types import ExpectedTotal
from order.checkout.service import CheckoutService
from order.exceptions import (
    InvalidOrderDataError,
    OrderTotalChangedError,
)
from order.models import OrderVatLine
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionFactory
from tests.utils.checkout import (
    UNQUOTED,
    priced,
)
from tests.utils.checkout_quote import (
    FEE,
    QUOTE_PATH,
    SHIPPING,
    THRESHOLD,
    TOTAL,
    _address,
    _checkout,
    _choices,
    _guards,
    _money,
    _post_order,
    _post_quote,
    _quote,
    _store_settings,
)
from tests.utils.fake_stripe import fake_stripe
from tests.utils.legal import checkout_acceptance, shown_legal_documents

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents"),
]


ORDER_PATH = "/api/v1/order"


@pytest.fixture(autouse=True)
def _features_on():
    with _store_settings():
        yield


class TestExpectedTotal:
    """An order created with ``expectedTotal`` exists only at that total."""

    def test_the_quoted_total_creates_the_order(self):
        checkout = _checkout()
        quote = _quote(checkout, **_choices(checkout))

        response = _post_order(checkout, **_guards(quote))

        assert response.status_code == status.HTTP_201_CREATED, response.content
        order = Order.objects.get()
        assert ExpectedTotal.of(order.amount_due) == ExpectedTotal(2500, "EUR")

    def _post_without_total(self, checkout, **extra):
        return checkout.client.post(
            reverse("order-list"),
            {
                **_address(checkout),
                "pay_way_id": checkout.pay_way.id,
                "terms_accepted": True,
                "legal_documents": shown_legal_documents(),
                **extra,
            },
            format="json",
            HTTP_X_CART_ID=str(checkout.cart.uuid),
        )

    def _assert_required(self, response) -> None:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, (
            response.content
        )
        [error] = response.json()["fields"]["expectedTotal"]
        assert error["code"] == "required"
        assert not Order.objects.exists()

    def test_an_order_without_one_is_refused(self, documented):
        checkout = _checkout()

        response = self._post_without_total(checkout)

        self._assert_required(response)
        documented(response, "/api/v1/order", "post")
        checkout.product.refresh_from_db()
        assert checkout.product.stock == 10
        assert checkout.cart.items.count() == 1

    def test_a_stripe_order_without_one_is_refused(self):
        checkout = _checkout()
        stripe = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
            cost=Money(FEE, "EUR"),
            free_threshold=Money(THRESHOLD, "EUR"),
        )
        with fake_stripe():
            response = self._post_without_total(checkout, pay_way_id=stripe.id)

        self._assert_required(response)

    def test_another_total_is_409_with_the_quote(self, documented):
        checkout = _checkout()
        quote = _quote(checkout, **_choices(checkout))

        response = _post_order(
            checkout,
            expected_total={"amount": 2499, "currency": "EUR"},
            expected_cart_digest=quote["cartDigest"],
        )

        assert response.status_code == status.HTTP_409_CONFLICT, (
            response.content
        )
        documented(response, ORDER_PATH, "post")
        body = response.json()
        assert body["code"] == "total_changed"
        # Not ``total_changed`` until the storefront in production lists
        # the value (``order.enum.create_error.TOTAL_CHANGED_CODE``).
        assert body["error"]["type"] == "invalid_order_data"
        quote = body["error"]["quote"]
        assert quote["expectedTotal"] == {"amount": 2500, "currency": "EUR"}
        assert _money(quote["amountDue"]) == TOTAL
        assert _money(quote["shipping"]["price"]) == SHIPPING
        # Nothing was created or taken.
        assert not Order.objects.exists()
        checkout.product.refresh_from_db()
        assert checkout.product.stock == 10
        assert checkout.cart.items.count() == 1

    def test_a_price_changed_after_the_quote(self):
        checkout = _checkout()
        quote = _quote(checkout, **_choices(checkout))
        checkout.product.price = Money(Decimal("21.00"), "EUR")
        checkout.product.save()

        response = _post_order(checkout, **_guards(quote))

        assert response.status_code == status.HTTP_409_CONFLICT, (
            response.content
        )
        # A line's price is part of the cart's digest, which is named
        # before the total.
        assert response.json()["code"] == "cart_changed"
        fresh = response.json()["error"]["quote"]
        assert fresh["expectedTotal"] == {"amount": 2600, "currency": "EUR"}
        assert not Order.objects.exists()

        again = _post_order(checkout, **_guards(fresh))

        assert again.status_code == status.HTTP_201_CREATED, again.content

    def test_another_currency_is_another_total(self):
        checkout = _checkout()
        quote = _quote(checkout, **_choices(checkout))

        response = _post_order(
            checkout,
            expected_total={"amount": 2500, "currency": "USD"},
            expected_cart_digest=quote["cartDigest"],
        )

        assert response.status_code == status.HTTP_409_CONFLICT, (
            response.content
        )
        assert not Order.objects.exists()

    def test_a_malformed_total_is_a_validation_error(self):
        checkout = _checkout()

        response = _post_order(
            checkout, expected_total={"amount": -1, "currency": "EUR"}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "expectedTotal" in response.json()
        assert not Order.objects.exists()

    def test_a_stripe_order_compares_it_too(self):
        """Stripe is paid after the order, so the order exists only at the
        quoted total and its payment is opened for that amount."""
        checkout = _checkout()
        stripe = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
            cost=Money(FEE, "EUR"),
            free_threshold=Money(THRESHOLD, "EUR"),
        )

        with fake_stripe():
            digest = _quote(
                checkout, **{**_choices(checkout), "pay_way_id": stripe.id}
            )["cartDigest"]

        def create(expected_total):
            return CheckoutService.create_order_from_cart(
                legal_acceptance=checkout_acceptance(),
                cart=checkout.cart,
                shipping_address=_address(checkout),
                pay_way=stripe,
                user=checkout.user,
                expected_total=expected_total,
                expected_cart_digest=digest,
            )

        with pytest.raises(OrderTotalChangedError) as refused:
            create(ExpectedTotal(2499, "EUR"))
        assert refused.value.quote.expected_total == ExpectedTotal(2500, "EUR")
        assert not Order.objects.exists()

        order = create(ExpectedTotal(2500, "EUR"))

        assert ExpectedTotal.of(order.amount_due) == ExpectedTotal(2500, "EUR")
        assert order.payment_id is None


class TestDeductions:
    """Loyalty points are a discount, gift cards are payment: both are
    rows of the quote, and neither is taken by an order that is refused."""

    def _member(self, points: int):
        checkout = _checkout()
        PointsTransactionFactory(
            user=checkout.user,
            points=points,
            transaction_type=TransactionType.EARN,
        )
        return checkout

    def test_points_and_gift_cards_are_rows(self, documented):
        checkout = self._member(500)
        card = GiftCardFactory(initial_value=Money(Decimal("10.00"), "EUR"))

        response = _post_quote(
            checkout,
            **_choices(checkout),
            loyalty_points_to_redeem=500,
            gift_card_codes=[card.code],
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        documented(response, QUOTE_PATH, "post")
        quote = response.json()
        assert _money(quote["grandTotal"]) == TOTAL
        assert _money(quote["loyaltyDiscount"]) == Decimal("5.00")
        assert _money(quote["giftCardAmount"]) == Decimal("10.00")
        assert _money(quote["amountDue"]) == Decimal("10.00")
        assert quote["expectedTotal"] == {"amount": 1000, "currency": "EUR"}
        # A quote redeems nothing.
        assert LoyaltyService.get_user_balance(checkout.user) == 500
        assert card.balance.amount == Decimal("10.00")

    def test_a_refused_total_takes_no_points_and_no_card_balance(self):
        checkout = self._member(500)
        card = GiftCardFactory(initial_value=Money(Decimal("10.00"), "EUR"))
        deductions = {
            "loyalty_points_to_redeem": 500,
            "gift_card_codes": [card.code],
        }

        quote = _quote(checkout, **_choices(checkout), **deductions)

        response = _post_order(
            checkout,
            **deductions,
            expected_total={"amount": 2500, "currency": "EUR"},
            expected_cart_digest=quote["cartDigest"],
        )

        assert response.status_code == status.HTTP_409_CONFLICT, (
            response.content
        )
        assert response.json()["code"] == "total_changed"
        fresh = response.json()["error"]["quote"]
        assert _money(fresh["loyaltyDiscount"]) == Decimal("5.00")
        assert _money(fresh["giftCardAmount"]) == Decimal("10.00")
        assert fresh["expectedTotal"] == {"amount": 1000, "currency": "EUR"}
        assert not Order.objects.exists()
        assert LoyaltyService.get_user_balance(checkout.user) == 500
        assert card.balance.amount == Decimal("10.00")
        assert not GiftCardTransaction.objects.filter(
            kind=GiftCardTransactionKind.REDEEM
        ).exists()
        checkout.product.refresh_from_db()
        assert checkout.product.stock == 10
        assert checkout.cart.items.count() == 1

        again = _post_order(checkout, **deductions, **_guards(fresh))

        assert again.status_code == status.HTTP_201_CREATED, again.content
        order = Order.objects.get()
        assert order.amount_due.amount == Decimal("10.00")
        assert LoyaltyService.get_user_balance(checkout.user) == 0
        assert card.balance.amount == 0

    def test_points_pay_for_goods_never_for_shipping_or_the_fee(self):
        """20.00 of goods less a 15.00 promotion leave 5.00 to pay for
        them. Points may take those 5.00 and no more: before, the cap was
        the goods before the promotion, and 10.00 of points also paid the
        delivery and the fee."""
        checkout = self._member(1000)
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal("15.00"),
        )

        too_many = _post_quote(
            checkout, **_choices(checkout), loyalty_points_to_redeem=1000
        )
        order_too_many = _post_order(
            checkout, loyalty_points_to_redeem=1000, expected_total=UNQUOTED
        )
        quote = _quote(
            checkout, **_choices(checkout), loyalty_points_to_redeem=500
        )

        assert too_many.status_code == status.HTTP_400_BAD_REQUEST
        assert too_many.json()["code"] == "loyalty_redemption_invalid"
        assert order_too_many.status_code == status.HTTP_400_BAD_REQUEST
        assert not Order.objects.exists()
        assert LoyaltyService.get_user_balance(checkout.user) == 1000
        assert _money(quote["loyaltyDiscount"]) == Decimal("5.00")
        assert _money(quote["amountDue"]) == SHIPPING + FEE

        response = _post_order(
            checkout,
            loyalty_points_to_redeem=500,
            **_guards(quote),
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert Order.objects.get().amount_due.amount == SHIPPING + FEE

    def test_points_worth_half_a_cent_are_rounded_once(self):
        """103 points at 200 a euro are 0.515: the quote, the order and
        the per-line snapshots the receipt reads must hold one figure.
        Unrounded, the order kept 0.52 and its lines 0.51, and creation
        failed when the VAT lines were written."""
        checkout = self._member(103)

        with _store_settings(LOYALTY_REDEMPTION_RATIO_EUR=200.0):
            quote = _quote(
                checkout, **_choices(checkout), loyalty_points_to_redeem=103
            )
            response = _post_order(
                checkout,
                loyalty_points_to_redeem=103,
                **_guards(quote),
            )

        assert _money(quote["loyaltyDiscount"]) == Decimal("0.52")
        assert quote["expectedTotal"] == {"amount": 2448, "currency": "EUR"}
        assert response.status_code == status.HTTP_201_CREATED, response.content
        order = Order.objects.get()
        assert order.loyalty_discount.amount == Decimal("0.52")
        assert order.amount_due.amount == Decimal("24.48")
        assert sum(
            item.discount_allocation.amount for item in order.items.all()
        ) == Decimal("0.52")
        assert OrderVatLine.objects.filter(order=order).exists()


def test_an_order_that_does_not_add_up_to_its_quote_is_not_created():
    """The order is built from the quote's rows, so its own sum is the
    quote's total. A charge that reached one and not the other fails the
    creation instead of producing an order no payment matches."""
    checkout = _checkout()
    creation = priced(
        legal_acceptance=checkout_acceptance(),
        cart=checkout.cart,
        shipping_address=_address(checkout),
        pay_way=checkout.pay_way,
        user=checkout.user,
    )

    with (
        patch.object(
            Order,
            "calculate_order_total_amount",
            return_value=Money(Decimal("1.00"), "EUR"),
        ),
        pytest.raises(
            InvalidOrderDataError, match="do not add up to the total"
        ),
    ):
        CheckoutService.create_order_from_cart(**creation)

    assert not Order.objects.exists()
    checkout.product.refresh_from_db()
    assert checkout.product.stock == 10
