"""A changed checkout can use again what the order it replaces spent (#694).

The cart is priced, on the quote and at creation alike, as if its own
replaceable orders did not exist: the coupon use, the first order, the
gift card money and the points are the new order's to use. And an order
canceled before it was paid used no coupon, for anybody.
"""

from __future__ import annotations

import threading
from contextlib import suppress
from decimal import Decimal

import pytest
from django.db import connection
from django.db.models import Sum
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from djmoney.money import Money
from extra_settings.models import Setting
from rest_framework.test import APIClient

from cart.models.cart import Cart
from cart.models.item import CartItem
from cart.services import CartService
from giftcard import signals as giftcard_signals
from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCard, GiftCardTransaction
from giftcard.tasks import credit_refund_to_gift_cards
from loyalty import signals as loyalty_signals
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService
from loyalty.tasks import reverse_order_points
from order.checkout import supersede
from order.checkout.service import CheckoutService
from order.closed_unpaid import closed_unpaid_q
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import InvalidCouponError, InvalidGiftCardError
from order.lifecycle.service import OrderLifecycleService
from order.models.order import (
    AMOUNT_MISMATCH_FLAG,
    PAYMENTS_AFTER_CANCEL_KEY,
    Order,
)
from order.payments.payment_review import PaymentReviewService
from order.payments.service import PaymentSettlementService
from pay_way.services import PayWayService
from promotion.coupons import CouponError, CouponService
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionCodeFactory, PromotionFactory
from promotion.models import (
    CartPromotionCode,
    Promotion,
    PromotionCode,
    PromotionRedemption,
)
from tests.utils.concurrency import in_thread
from tests.utils.guest_checkout import STOCK, GuestCheckout
from tests.utils.sql_locks import first_lock_position
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


@pytest.fixture(autouse=True)
def _switches():
    for name in (
        "PROMOTIONS_ENABLED",
        "GIFT_CARDS_ENABLED",
        "LOYALTY_ENABLED",
    ):
        Setting.objects.update_or_create(
            name=name, defaults={"value_type": "bool", "value_bool": True}
        )


def _coupon(*, code_limit=None, **limits):
    promotion = PromotionFactory(
        trigger=PromotionTrigger.CODE,
        benefit_type=BenefitType.FIXED_AMOUNT,
        benefit_value=Decimal("1.00"),
        **limits,
    )
    return PromotionCodeFactory(
        promotion=promotion, code="WELCOME", usage_limit=code_limit
    )


def _unpaid() -> list[int]:
    return list(
        Order.objects.holding_stock_for_online_payment().values_list(
            "pk", flat=True
        )
    )


LIMITS = [
    pytest.param({"usage_limit_per_customer": 1}, id="once per customer"),
    pytest.param({"usage_limit_total": 1}, id="once in all"),
    pytest.param({"code_limit": 1}, id="single-use code"),
    pytest.param({"first_order_only": True}, id="first order"),
]


class TestACoupon:
    @pytest.mark.parametrize("limits", LIMITS)
    def test_carries_over_as_often_as_the_checkout_changes(self, limits):
        checkout = GuestCheckout()
        CouponService.apply(checkout.cart, _coupon(**limits).code)
        first = checkout.order()
        assert first.discount_amount == Money("1.00", "EUR")

        second = checkout.order(street="Stadiou")
        third = checkout.order(street="Panepistimiou")

        assert second.discount_amount == Money("1.00", "EUR")
        assert third.discount_amount == Money("1.00", "EUR")
        assert third.amount_due == first.amount_due
        assert _unpaid() == [third.pk]

    def test_an_automatic_first_order_offer_carries_over(self):
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal("1.00"),
            first_order_only=True,
        )
        checkout = GuestCheckout()
        first = checkout.order()
        assert first.discount_amount == Money("1.00", "EUR")

        assert checkout.order(street="Stadiou").discount_amount == Money(
            "1.00", "EUR"
        )

    def test_the_same_checkout_still_resumes_its_order(self):
        checkout = GuestCheckout()
        CouponService.apply(
            checkout.cart, _coupon(usage_limit_per_customer=1).code
        )
        first = checkout.order()

        assert checkout.order().pk == first.pk
        assert PromotionRedemption.objects.count() == 1

    def test_follows_its_order_into_the_cart_of_a_guest_who_signs_in(self):
        checkout = GuestCheckout()
        CouponService.apply(
            checkout.cart, _coupon(usage_limit_per_customer=1).code
        )
        checkout.order()
        user = UserAccountFactory(num_addresses=0)
        own = Cart.objects.create(user=user)
        request = RequestFactory().get("/")
        request.user = user

        CartService(request=request).merge_carts(checkout.cart, own)

        checkout.cart = own
        new = checkout.order(extra={"user": user}, street="Stadiou")
        assert new.discount_amount == Money("1.00", "EUR")
        assert _unpaid() == [new.pk]

    def test_leaves_the_cart_once_its_order_is_paid(self):
        checkout = GuestCheckout()
        CouponService.apply(checkout.cart, _coupon().code)
        order = checkout.order()
        assert CartPromotionCode.objects.filter(cart=checkout.cart).exists()
        Order.objects.filter(pk=order.pk).update(payment_id="pi_paid")
        CartItem.objects.filter(pk=checkout.item.pk).update(quantity=3)

        PaymentSettlementService.handle_payment_succeeded(
            "pi_paid", captured=order.calculate_order_total_amount()
        )

        assert checkout.cart.items.get().quantity == 2, "the cart stands"
        assert not CartPromotionCode.objects.filter(cart=checkout.cart).exists()

    def test_another_code_put_on_since_stays_when_the_order_is_paid(self):
        checkout = GuestCheckout()
        CouponService.apply(checkout.cart, _coupon().code)
        order = checkout.order()
        Order.objects.filter(pk=order.pk).update(payment_id="pi_paid")
        CartItem.objects.filter(pk=checkout.item.pk).update(quantity=3)
        other = PromotionCodeFactory(
            promotion=PromotionFactory(trigger=PromotionTrigger.CODE)
        )
        CouponService.apply(checkout.cart, other.code)

        PaymentSettlementService.handle_payment_succeeded(
            "pi_paid", captured=order.calculate_order_total_amount()
        )

        assert CartPromotionCode.objects.get(cart=checkout.cart).code == other

    @pytest.mark.usefixtures("checkout_legal_documents")
    def test_the_quote_endpoint_shows_it(self, monkeypatch):
        monkeypatch.setattr(
            PayWayService, "is_provider_configured", lambda _code: True
        )
        checkout = GuestCheckout()
        CouponService.apply(
            checkout.cart, _coupon(usage_limit_per_customer=1).code
        )
        checkout.order()

        quote = APIClient().post(
            reverse("cart-quote"),
            {
                "countryId": checkout.country.alpha_2,
                "shippingKind": "home_delivery",
                "email": "maria@example.com",
                "payWayId": checkout.viva.id,
            },
            format="json",
            HTTP_X_CART_ID=str(checkout.cart.uuid),
        )

        assert quote.status_code == 200, quote.json()
        assert Decimal(str(quote.json()["discountTotal"])) == Decimal("1.00")
        assert quote.json()["appliedCoupons"][0]["rejection"] is None


class TestTheUseOfAnOrderNeverPaid:
    @pytest.mark.parametrize("limits", LIMITS)
    def test_is_given_back_when_it_is_canceled(self, limits):
        """By anybody and on any cart, not only when it is replaced."""
        checkout = GuestCheckout()
        code = _coupon(**limits).code
        CouponService.apply(checkout.cart, code)
        OrderLifecycleService.cancel_order(
            checkout.order(), customer_initiated=False
        )

        other = GuestCheckout()
        CouponService.apply(other.cart, code)

        assert other.order().discount_amount == Money("1.00", "EUR")

    @pytest.mark.parametrize("limits", LIMITS)
    def test_stands_while_the_order_waits_for_its_payment(self, limits):
        checkout = GuestCheckout()
        code = _coupon(**limits).code
        CouponService.apply(checkout.cart, code)
        checkout.order()

        other = GuestCheckout()
        CartPromotionCode.objects.create(
            cart=other.cart, code=PromotionCode.objects.get(code=code)
        )
        with pytest.raises(InvalidCouponError):
            other.order()

    @pytest.mark.parametrize("announced", [True, False])
    @pytest.mark.parametrize(
        "payment_status",
        [
            PaymentStatus.COMPLETED,
            PaymentStatus.REFUNDED,
            PaymentStatus.PARTIALLY_REFUNDED,
        ],
    )
    def test_stands_when_the_order_was_paid_before_its_cancel(
        self, payment_status, announced
    ):
        """Announced or not: a paid order whose confirmation email was off
        has no ``confirmed_at``."""
        checkout = GuestCheckout()
        code = _coupon(usage_limit_total=1, first_order_only=True).code
        CouponService.apply(checkout.cart, code)
        order = checkout.order()
        order.confirmed_at = order.created_at if announced else None
        order.status = OrderStatus.CANCELED
        order.payment_status = payment_status
        order.save()

        with pytest.raises(CouponError):
            CouponService.apply(GuestCheckout().cart, code)
        assert PromotionRedemption.objects.counted(without=()).count() == 1
        assert Order.objects.exclude(closed_unpaid_q()).get() == order

    def test_stands_when_a_paid_orders_second_payment_lands_after(self):
        checkout = GuestCheckout()
        code = _coupon(usage_limit_total=1).code
        CouponService.apply(checkout.cart, code)
        order = checkout.order()
        Order.objects.filter(pk=order.pk).update(payment_id="pi_first")
        PaymentSettlementService.handle_payment_succeeded(
            "pi_first", captured=order.calculate_order_total_amount()
        )
        order.refresh_from_db()
        OrderLifecycleService.cancel_order(
            order, refund_payment=False, customer_initiated=False
        )
        order.refresh_from_db()
        assert PaymentReviewService.is_payment_after_cancel(order)
        PaymentReviewService.record_payment_after_cancel(
            order, payment_id="pi_second", payment_method="stripe"
        )

        order.refresh_from_db()
        assert PAYMENTS_AFTER_CANCEL_KEY in order.metadata
        with pytest.raises(CouponError):
            CouponService.apply(GuestCheckout().cart, code)

    def test_a_payment_after_the_cancel_does_not_take_it_again(self):
        checkout = GuestCheckout()
        code = _coupon(usage_limit_total=1).code
        CouponService.apply(checkout.cart, code)
        order = checkout.order()
        Order.objects.filter(pk=order.pk).update(payment_id="pi_late")
        total = order.calculate_order_total_amount()
        OrderLifecycleService.cancel_order(order, customer_initiated=False)
        PaymentSettlementService.handle_payment_succeeded(
            "pi_late", captured=total
        )

        order.refresh_from_db()
        assert order.is_paid
        CouponService.apply(GuestCheckout().cart, code)
        assert not Order.objects.exclude(closed_unpaid_q()).exists()

    def test_a_deleted_orders_use_stands(self):
        promotion = _coupon(usage_limit_total=1).promotion
        PromotionRedemption.objects.create(
            promotion=promotion, order=None, amount=Money(1, "EUR")
        )

        counted = PromotionRedemption.objects.counted(without=())

        assert counted.count() == 1
        assert not (
            Promotion.objects.publicly_listable()
            .filter(pk=promotion.pk)
            .exists()
        )

    def test_the_offer_is_advertised_again(self):
        checkout = GuestCheckout()
        coupon = _coupon(usage_limit_total=1)
        CouponService.apply(checkout.cart, coupon.code)
        order = checkout.order()
        listed = Promotion.objects.publicly_listable().filter(
            pk=coupon.promotion_id
        )
        assert not listed.exists()

        OrderLifecycleService.cancel_order(order, customer_initiated=False)

        assert listed.exists()


class TestAGiftCard:
    @pytest.fixture(autouse=True)
    def _no_task_runs(self, monkeypatch):
        """The card gets its money back by the creation itself, not by the task the
        cancel queues for after the commit."""
        monkeypatch.setattr(
            giftcard_signals, "dispatch_on_commit", lambda *_a, **_k: None
        )

    def _order(self, checkout, card, **choices):
        return checkout.order(extra={"gift_card_codes": [card.code]}, **choices)

    def test_pays_for_the_new_order_and_is_spent_once(self):
        checkout = GuestCheckout()
        card = GiftCardFactory(initial_value=Money("5.00", "EUR"))
        first = self._order(checkout, card)
        assert card.balance == Money(0, "EUR")

        second = self._order(checkout, card, street="Stadiou")

        assert second.pk != first.pk
        assert second.gift_card_amount == Money("5.00", "EUR")
        assert second.amount_due == first.amount_due
        assert card.balance == Money(0, "EUR")
        # The cancel's own tasks run later, and find nothing left to give.
        credit_refund_to_gift_cards(first.pk)
        assert card.balance == Money(0, "EUR")
        assert card.transactions.aggregate(total=Sum("amount"))["total"] == 0, (
            "the ledger went below zero"
        )

    def test_left_out_of_the_new_order_has_its_money_back(self):
        checkout = GuestCheckout()
        card = GiftCardFactory(initial_value=Money("5.00", "EUR"))
        self._order(checkout, card)

        request = checkout.request(street="Stadiou")
        with CaptureQueriesContext(connection) as queries:
            CheckoutService.create_order_from_cart(**request)

        assert card.balance == Money("5.00", "EUR")
        # With the quote's locks, as a card that is typed: before the orders.
        cards, orders = (
            first_lock_position(queries.captured_queries, table)
            for table in ("giftcard", "order_order")
        )
        assert cards is not None and orders is not None
        assert cards < orders

    @staticmethod
    def _checked(card, *, user=None, **headers) -> tuple[Decimal, bool]:
        """What ``giftcard/check`` says the card can pay."""
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        answer = client.post(
            reverse("giftcard:giftcard-check"),
            {"code": card.code},
            format="json",
            **headers,
        )
        assert answer.status_code == 200, answer.json()
        body = answer.json()
        return Decimal(str(body["balance"])), body["isRedeemable"]

    def test_typed_again_reads_what_the_new_order_can_spend(self):
        """Back from the payment page, on the guest's own cart alone."""
        checkout = GuestCheckout()
        card = GiftCardFactory(initial_value=Money("5.00", "EUR"))
        self._order(checkout, card)
        own = {"HTTP_X_CART_ID": str(checkout.cart.uuid)}
        other = {"HTTP_X_CART_ID": str(GuestCheckout().cart.uuid)}

        assert self._checked(card, **own) == (Decimal(5), True)
        assert self._checked(card, **other) == (Decimal(0), False)
        assert self._checked(card) == (Decimal(0), False)

    def test_is_empty_beside_an_order_left_alone(self):
        checkout = GuestCheckout()
        card = GiftCardFactory(initial_value=Money("5.00", "EUR"))
        order = self._order(checkout, card)
        order.metadata[AMOUNT_MISMATCH_FLAG] = {"expected_amount": "1"}
        order.save(update_fields=["metadata"])

        assert self._checked(card, HTTP_X_CART_ID=str(checkout.cart.uuid)) == (
            Decimal(0),
            False,
        )

    def test_an_accounts_cart_is_named_by_its_session_alone(self):
        """Its uuid sent by somebody else names no cart."""
        checkout = GuestCheckout()
        owner = UserAccountFactory(num_addresses=0)
        Cart.objects.filter(pk=checkout.cart.pk).update(user=owner)
        checkout.cart.refresh_from_db()
        card = GiftCardFactory(initial_value=Money("5.00", "EUR"))
        checkout.order(extra={"user": owner, "gift_card_codes": [card.code]})
        uuid = {"HTTP_X_CART_ID": str(checkout.cart.uuid)}
        stranger = UserAccountFactory(num_addresses=0)

        assert self._checked(card, user=owner) == (Decimal(5), True)
        assert self._checked(card, **uuid) == (Decimal(0), False)
        assert self._checked(card, user=stranger, **uuid) == (
            Decimal(0),
            False,
        )

    def test_another_cart_cannot_spend_what_the_order_holds(self):
        checkout = GuestCheckout()
        card = GiftCardFactory(initial_value=Money("5.00", "EUR"))
        self._order(checkout, card)

        with pytest.raises(InvalidGiftCardError):
            self._order(GuestCheckout(), card)


class TestPoints:
    @pytest.fixture(autouse=True)
    def _no_task_runs(self, monkeypatch):
        """The points come back by the creation itself, not by the task the
        cancel queues for after the commit."""
        monkeypatch.setattr(
            loyalty_signals, "dispatch_on_commit", lambda *_a, **_k: None
        )

    @pytest.fixture
    def shopper(self):
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user, points=200, transaction_type=TransactionType.BONUS
        )
        return user

    def _checkout(self, user) -> GuestCheckout:
        checkout = GuestCheckout()
        Cart.objects.filter(pk=checkout.cart.pk).update(user=user)
        checkout.cart.refresh_from_db()
        return checkout

    def _order(self, checkout, user, **choices):
        return checkout.order(
            extra={"user": user, "loyalty_points_to_redeem": 200}, **choices
        )

    def test_pay_for_the_new_order_and_are_spent_once(self, shopper):
        checkout = self._checkout(shopper)
        first = self._order(checkout, shopper)
        assert LoyaltyService.get_user_balance(shopper) == 0

        second = self._order(checkout, shopper, street="Stadiou")

        assert second.pk != first.pk
        assert second.loyalty_discount == first.loyalty_discount
        assert second.loyalty_discount.amount > 0
        assert LoyaltyService.get_user_balance(shopper) == 0
        reverse_order_points(first.pk)
        assert LoyaltyService.get_user_balance(shopper) == 0

    @staticmethod
    def _shown(user) -> int:
        """The balance ``loyalty/summary`` answers."""
        client = APIClient()
        client.force_authenticate(user=user)
        answer = client.get(reverse("loyalty:loyalty-summary"))
        assert answer.status_code == 200, answer.json()
        return answer.json()["pointsBalance"]

    def test_the_balance_is_what_the_new_order_can_spend(self, shopper):
        checkout = self._checkout(shopper)
        order = self._order(checkout, shopper)
        assert LoyaltyService.get_user_balance(shopper) == 0

        assert self._shown(shopper) == 200

        order.metadata[AMOUNT_MISMATCH_FLAG] = {"expected_amount": "1"}
        order.save(update_fields=["metadata"])
        assert self._shown(shopper) == 0, "an order left alone keeps them"

    def test_the_balance_without_a_cart_is_the_ledgers(self, shopper):
        checkout = self._checkout(shopper)
        self._order(checkout, shopper)
        Cart.objects.filter(pk=checkout.cart.pk).delete()

        assert self._shown(shopper) == 0

    def test_left_out_of_the_new_order_are_back(self, shopper):
        checkout = self._checkout(shopper)
        self._order(checkout, shopper)

        checkout.order(extra={"user": shopper}, street="Stadiou")

        assert LoyaltyService.get_user_balance(shopper) == 200


@pytest.mark.django_db(transaction=True)
class TestTheLastUseIsSpentOnce:
    """Real commits: the promotion and the card rows serialise the orders."""

    def test_a_replacement_and_another_shopper_at_once(self):
        checkout = GuestCheckout()
        coupon = _coupon(usage_limit_total=1)
        CouponService.apply(checkout.cart, coupon.code)
        checkout.order()
        replacement = checkout.request(street="Stadiou")
        other = GuestCheckout()
        CartPromotionCode.objects.create(cart=other.cart, code=coupon)
        rival = other.request()
        barrier = threading.Barrier(2)
        refused: list[BaseException] = []

        def place(request):
            barrier.wait(timeout=30)
            CheckoutService.create_order_from_cart(**request)

        ours = in_thread(lambda: place(replacement), refused)
        theirs = in_thread(lambda: place(rival), refused)
        ours.finish(60)
        theirs.finish(60)

        [error] = refused
        assert isinstance(error, InvalidCouponError)
        [kept] = Order.objects.holding_stock_for_online_payment()
        assert kept.street == "Stadiou"
        assert kept.discount_amount == Money("1.00", "EUR")
        assert PromotionRedemption.objects.counted(without=()).count() == 1

    def test_an_order_left_alone_while_the_new_one_is_priced(self, monkeypatch):
        """Priced without the earlier order, which is then flagged before it
        is locked: the creation runs again, and the coupon is that order's."""
        checkout = GuestCheckout()
        CouponService.apply(checkout.cart, _coupon(usage_limit_total=1).code)
        earlier = checkout.order()
        request = checkout.request(street="Stadiou")
        judge, failures = supersede.orders_to_replace, []

        def flag():
            earlier.metadata[AMOUNT_MISMATCH_FLAG] = {"expected_amount": "1"}
            earlier.save(update_fields=["metadata"])

        def flagged_first(cart, **kwargs):
            in_thread(flag, failures).finish(30)
            return judge(cart, **kwargs)

        monkeypatch.setattr(supersede, "orders_to_replace", flagged_first)

        with pytest.raises(InvalidCouponError):
            CheckoutService.create_order_from_cart(**request)

        assert not failures, failures
        assert Order.objects.count() == 1

    def test_two_changed_checkouts_and_one_gift_card(self):
        checkout = GuestCheckout()
        card = GiftCardFactory(initial_value=Money("5.00", "EUR"))
        checkout.order(extra={"gift_card_codes": [card.code]})
        requests_ = [
            checkout.request(
                extra={"gift_card_codes": [card.code]}, street=street
            )
            for street in ("Stadiou", "Panepistimiou")
        ]
        failures: list[BaseException] = []
        barrier = threading.Barrier(2)

        def place(request):
            barrier.wait(timeout=30)
            CheckoutService.create_order_from_cart(**request)

        workers = [
            in_thread(lambda r=request: place(r), failures)
            for request in requests_
        ]
        for worker in workers:
            worker.finish(60)

        assert not failures, failures
        [kept] = Order.objects.holding_stock_for_online_payment()
        assert kept.gift_card_amount == Money("5.00", "EUR")
        ledger = GiftCard.objects.get(pk=card.pk).transactions
        assert ledger.aggregate(total=Sum("amount"))["total"] == 0
        assert checkout.stock() == STOCK - 1

    def test_two_carts_whose_gift_cards_cross(self, monkeypatch):
        """Each cart types the card the other one's unpaid order holds, so
        each creation spends one card and gives money back to the other.
        Either card covers a whole order, whatever comes back to it."""
        carts = [GuestCheckout(), GuestCheckout()]
        cards = [
            GiftCardFactory(initial_value=Money("5.00", "EUR")) for _ in carts
        ]
        for checkout, card in zip(carts, cards, strict=True):
            checkout.order(extra={"gift_card_codes": [card.code]})
            GiftCardTransaction.objects.create(
                gift_card=card,
                kind=GiftCardTransactionKind.ADJUST,
                amount=Decimal(100),
            )
        requests_ = [
            checkout.request(
                extra={"gift_card_codes": [card.code]}, street="Stadiou"
            )
            for checkout, card in zip(carts, reversed(cards), strict=True)
        ]
        # Both hold the cards they price before either gives one back. A
        # creation that waits for the other's cards never arrives here, and
        # the one that did goes on alone.
        both_priced = threading.Barrier(2)
        give_back = supersede.replace

        def replace_together(orders):
            with suppress(threading.BrokenBarrierError):
                both_priced.wait(timeout=3)
            give_back(orders)

        monkeypatch.setattr(supersede, "replace", replace_together)
        failures: list[BaseException] = []
        workers = [
            in_thread(
                lambda r=request: CheckoutService.create_order_from_cart(**r),
                failures,
            )
            for request in requests_
        ]
        for worker in workers:
            worker.finish(60)

        assert not failures, failures
        assert _unpaid() == []
        placed = Order.objects.exclude(status=OrderStatus.CANCELED)
        assert len(placed) == 2
        assert all(order.is_paid for order in placed)
        assert sorted(card.balance.amount for card in cards) == sorted(
            105 - order.gift_card_amount.amount for order in placed
        )
