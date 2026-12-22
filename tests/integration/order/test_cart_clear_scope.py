"""Paying for an order clears that order's lines, not the whole cart.

An online order deliberately leaves the cart standing until the payment
lands — checkout keeps the cart while ``awaits_online_payment``, so a
shopper who presses Back still has a basket — and a hosted payment page
can stay open for hours. Anything the shopper adds during that window
belongs to them, not to the order being paid for.

The cart is a per-user singleton, so the order's cart and the shopper's
current cart are the same row. Only the LINES tell them apart.
"""

from __future__ import annotations

from decimal import Decimal
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import connection, transaction
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from djmoney.money import Money

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from cart.models import Cart, CartItem
from cart.services import CartService
from core.retry import TRANSIENT_ERRORS
from country.factories import CountryFactory
from order.checkout.service import CheckoutService
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models import Order
from order.models.item import OrderItem
from order.payments import cart_clear, stripe_settlement, viva_settlement
from order.payments.cart_clear import (
    clear_locked_cart_for_order,
    lock_cart_for_order_id,
)
from order.payments.service import PaymentSettlementService
from order.webhooks.idempotency import already_processed
from order.webhooks.stripe.payments import handle_stripe_payment_succeeded
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.checkout import priced
from tests.utils.concurrency import in_thread, wait_for_a_blocked_backend
from tests.utils.legal import checkout_acceptance
from tests.utils.shipping import enable_rate
from tests.utils.viva import verified_payment
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def _ordered(order, product, quantity):
    return OrderItem.objects.create(
        order=order,
        product=product,
        quantity=quantity,
        price=Money(Decimal("10.00"), "EUR"),
        sort_order=1,
    )


def _clear_as_settlement_does(order):
    """Lock the order's cart and clear its lines, as a settlement does."""
    with transaction.atomic():
        clear_locked_cart_for_order(order, lock_cart_for_order_id(order.pk))


def test_an_item_added_while_the_payment_was_open_survives():
    user = UserAccountFactory(num_addresses=0)
    ordered_product = ProductFactory(num_images=0, num_reviews=0)
    added_later = ProductFactory(num_images=0, num_reviews=0)

    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=ordered_product, quantity=2)

    order = OrderFactory(user=user, num_order_items=0)
    _ordered(order, ordered_product, 2)

    # The shopper goes back to the store while the hosted page is open.
    CartItemFactory(cart=cart, product=added_later, quantity=1)

    _clear_as_settlement_does(order)

    cart.refresh_from_db()
    remaining = list(cart.items.values_list("product_id", flat=True))
    assert remaining == [added_later.id], (
        "the shopper's newly added item was destroyed with the order's"
    )


def test_a_cart_holding_only_the_order_is_removed():
    user = UserAccountFactory(num_addresses=0)
    product = ProductFactory(num_images=0, num_reviews=0)

    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=product, quantity=3)

    order = OrderFactory(user=user, num_order_items=0)
    _ordered(order, product, 3)

    _clear_as_settlement_does(order)

    assert not Cart.objects.filter(pk=cart.pk).exists()


def test_extra_quantity_of_an_ordered_product_is_kept():
    """Two of X were ordered; the shopper then added a third."""
    user = UserAccountFactory(num_addresses=0)
    product = ProductFactory(num_images=0, num_reviews=0)

    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=product, quantity=3)

    order = OrderFactory(user=user, num_order_items=0)
    _ordered(order, product, 2)

    _clear_as_settlement_does(order)

    cart.refresh_from_db()
    assert cart.items.get(product=product).quantity == 1


def test_a_line_the_cart_never_had_removes_nothing():
    """Promotion gifts are injected onto the order at creation and were
    never cart items."""
    user = UserAccountFactory(num_addresses=0)
    ordered_product = ProductFactory(num_images=0, num_reviews=0)
    gift = ProductFactory(num_images=0, num_reviews=0)

    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=ordered_product, quantity=1)

    order = OrderFactory(user=user, num_order_items=0)
    _ordered(order, ordered_product, 1)
    _ordered(order, gift, 1)

    _clear_as_settlement_does(order)

    assert not Cart.objects.filter(pk=cart.pk).exists()


def test_guest_cart_is_scoped_by_the_snapshot_uuid():
    product = ProductFactory(num_images=0, num_reviews=0)
    # Created directly: CartFactory does get_or_create on ``user``, so a
    # second CartFactory(user=None) hands back the same guest row.
    guest_cart = Cart.objects.create(user=None)
    CartItemFactory(cart=guest_cart, product=product, quantity=1)

    other_cart = Cart.objects.create(user=None)
    CartItemFactory(cart=other_cart, product=product, quantity=1)

    order = OrderFactory(user=None, num_order_items=0)
    order.metadata = {"cart_snapshot": {"cart_uuid": str(guest_cart.uuid)}}
    order.save(update_fields=["metadata"])
    _ordered(order, product, 1)

    _clear_as_settlement_does(order)

    assert not Cart.objects.filter(pk=guest_cart.pk).exists()
    assert Cart.objects.filter(pk=other_cart.pk).exists()


def test_a_promotion_gift_of_an_ordered_product_keeps_the_shoppers_extra_unit():
    """Buy-2-get-1-free injects a €0 line for the same product; if the
    shopper added a 3rd unit while paying, only the 2 units from
    ``checkout_fingerprint.lines`` are removed."""
    user = UserAccountFactory(num_addresses=0)
    product = ProductFactory(num_images=0, num_reviews=0)

    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=product, quantity=3)

    order = OrderFactory(
        user=user,
        pay_way=PayWayFactory.create_online_payment("stripe"),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
        metadata={
            "cart_snapshot": {"cart_uuid": str(cart.uuid)},
            "checkout_fingerprint": {"lines": {str(product.pk): 2}},
        },
    )
    _ordered(order, product, 2)
    _ordered(order, product, 1)  # injected free gift

    _clear_as_settlement_does(order)

    cart.refresh_from_db()
    assert cart.items.get(product=product).quantity == 1


class TestSettlementClearsCartAtomicallyOnce:
    """Every online settlement path removes the order's lines inside its own
    transaction (before any ``on_commit`` callback runs) and never removes a
    second unit when a follow-up or redelivered event arrives (#839)."""

    @staticmethod
    def _order_and_cart(*, provider_code: str, extra_qty: int = 1):
        user = UserAccountFactory(num_addresses=0)
        product = ProductFactory(num_images=0, num_reviews=0)
        cart = CartFactory(user=user, num_cart_items=0)
        CartItemFactory(cart=cart, product=product, quantity=1 + extra_qty)
        pay_way = PayWayFactory.create_online_payment(provider_code)
        order = OrderFactory(
            user=user,
            pay_way=pay_way,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            num_order_items=0,
            metadata={"cart_snapshot": {"cart_uuid": str(cart.uuid)}},
        )
        _ordered(order, product, 1)
        return order, cart, product

    def test_stripe_payment_intent_clears_inside_transaction_and_once(self):
        order, cart, product = self._order_and_cart(provider_code="stripe")
        order.payment_id = "pi_clear_once_1"
        order.save(update_fields=["payment_id"])
        total = order.calculate_order_total_amount()

        PaymentSettlementService.handle_payment_succeeded(
            "pi_clear_once_1", captured=total
        )

        # Even inside django_db's un-committed test transaction (no on_commit
        # callbacks fired), the order's unit is already gone while the
        # shopper's extra unit survives.
        assert cart.items.get(product=product).quantity == 1

        # Redelivered payment_intent.succeeded and a follow-up Checkout Session
        # event must not remove the shopper's remaining unit.
        PaymentSettlementService.handle_payment_succeeded(
            "pi_clear_once_1", captured=total
        )
        stripe_settlement.settle_checkout_session(
            order.pk,
            session_id="cs_after_pi_1",
            payment_intent_id="pi_clear_once_1",
            captured=total,
        )
        assert cart.items.get(product=product).quantity == 1

    def test_stripe_checkout_session_clears_inside_transaction_and_once(self):
        order, cart, product = self._order_and_cart(provider_code="stripe")
        total = order.calculate_order_total_amount()

        stripe_settlement.settle_checkout_session(
            order.pk,
            session_id="cs_clear_once_1",
            payment_intent_id="pi_from_cs_1",
            captured=total,
        )

        assert cart.items.get(product=product).quantity == 1

        # Follow-up payment_intent.succeeded for the same intent leaves the
        # remaining unit untouched.
        PaymentSettlementService.handle_payment_succeeded(
            "pi_from_cs_1", captured=total
        )
        assert cart.items.get(product=product).quantity == 1

    def test_viva_settlement_clears_inside_transaction_and_once(
        self, monkeypatch
    ):
        order, cart, product = self._order_and_cart(provider_code="viva_wallet")
        order.metadata["viva_order_codes"] = ["OC_CLEAR_1"]
        order.save(update_fields=["metadata"])
        monkeypatch.setattr(
            viva_settlement,
            "verify_transaction",
            lambda _tid: (
                PaymentStatus.COMPLETED,
                verified_payment(order, "OC_CLEAR_1"),
            ),
        )

        viva_settlement.apply_event(
            order,
            event_type_id=viva_settlement.VIVA_TRANSACTION_PAYMENT_CREATED,
            event_data={"StatusId": "F"},
            transaction_id="viva_txn_clear_1",
            order_code="OC_CLEAR_1",
            status_id="F",
            handle=viva_settlement.handle_payment_created,
            read=viva_settlement.read_payment_created,
        )

        assert cart.items.get(product=product).quantity == 1

        # A redelivery of the same transaction does not remove the extra unit.
        viva_settlement.apply_event(
            order,
            event_type_id=viva_settlement.VIVA_TRANSACTION_PAYMENT_CREATED,
            event_data={"StatusId": "F"},
            transaction_id="viva_txn_clear_1",
            order_code="OC_CLEAR_1",
            status_id="F",
            handle=viva_settlement.handle_payment_created,
            read=viva_settlement.read_payment_created,
        )
        assert cart.items.get(product=product).quantity == 1

        # A second transaction for the same settled order does not remove the
        # extra unit either.
        viva_settlement.apply_event(
            order,
            event_type_id=viva_settlement.VIVA_TRANSACTION_PAYMENT_CREATED,
            event_data={"StatusId": "F"},
            transaction_id="viva_txn_clear_2",
            order_code="OC_CLEAR_1",
            status_id="F",
            handle=viva_settlement.handle_payment_created,
            read=viva_settlement.read_payment_created,
        )
        assert cart.items.get(product=product).quantity == 1

    def test_payment_after_cancel_keeps_the_cart(self):
        order, cart, product = self._order_and_cart(
            provider_code="stripe", extra_qty=0
        )
        order.payment_id = "pi_after_cancel_cart"
        order.status = OrderStatus.CANCELED
        order.payment_status = PaymentStatus.CANCELED
        order.save(update_fields=["payment_id", "status", "payment_status"])

        PaymentSettlementService.handle_payment_succeeded(
            "pi_after_cancel_cart",
            captured=order.calculate_order_total_amount(),
        )

        assert cart.items.get(product=product).quantity == 1

    def test_amount_mismatch_keeps_the_cart(self):
        order, cart, product = self._order_and_cart(
            provider_code="stripe", extra_qty=0
        )
        order.payment_id = "pi_mismatch_cart"
        order.save(update_fields=["payment_id"])

        PaymentSettlementService.handle_payment_succeeded(
            "pi_mismatch_cart",
            captured=Money(Decimal("1.00"), "EUR"),
        )

        assert cart.items.get(product=product).quantity == 1


def _guest_order(guest_cart: Cart, product, payment_id: str):
    order = OrderFactory(
        user=None,
        pay_way=PayWayFactory.create_online_payment("stripe"),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
        payment_id=payment_id,
        metadata={"cart_snapshot": {"cart_uuid": str(guest_cart.uuid)}},
    )
    _ordered(order, product, 1)
    return order


def _sign_in_with(guest_cart: Cart, user) -> Cart:

    request = RequestFactory().get("/")
    request.user = user
    request.META["HTTP_X_CART_ID"] = str(guest_cart.uuid)
    request.session = MagicMock()
    cart = CartService(request=request).cart
    assert cart is not None
    return cart


class TestAGuestWhoSignsInWhilePaying:
    """A guest who signs in while the hosted payment page is open has the
    guest cart merged into their own and deleted. The order still awaiting
    its payment moves with it, so its settlement clears its paid lines from
    the cart the shopper now has, and they cannot be ordered again."""

    def _sign_in_with(self, guest_cart: Cart, user) -> Cart:
        return _sign_in_with(guest_cart, user)

    def test_the_paid_lines_leave_the_merged_cart(self):
        product = ProductFactory(num_images=0, num_reviews=0)
        guest_cart = CartFactory(user=None, num_cart_items=0)
        CartItemFactory(cart=guest_cart, product=product, quantity=1)
        order = OrderFactory(
            user=None,
            pay_way=PayWayFactory.create_online_payment("stripe"),
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            num_order_items=0,
            payment_id="pi_signed_in_meanwhile",
            metadata={"cart_snapshot": {"cart_uuid": str(guest_cart.uuid)}},
        )
        _ordered(order, product, 1)
        user = UserAccountFactory(num_addresses=0)

        own_cart = self._sign_in_with(guest_cart, user)

        assert not Cart.objects.filter(pk=guest_cart.pk).exists()
        assert own_cart.items.get(product=product).quantity == 1
        order.refresh_from_db()
        assert order.metadata["cart_snapshot"]["cart_uuid"] == str(
            own_cart.uuid
        )

        PaymentSettlementService.handle_payment_succeeded(
            "pi_signed_in_meanwhile",
            captured=order.calculate_order_total_amount(),
        )

        assert not own_cart.items.filter(product=product).exists()

    def test_a_shopper_who_had_the_product_keeps_their_own_units(self):
        product = ProductFactory(num_images=0, num_reviews=0, stock=10)
        user = UserAccountFactory(num_addresses=0)
        own_cart = CartFactory(user=user, num_cart_items=0)
        CartItemFactory(cart=own_cart, product=product, quantity=2)
        guest_cart = CartFactory(user=None, num_cart_items=0)
        CartItemFactory(cart=guest_cart, product=product, quantity=1)
        order = _guest_order(guest_cart, product, "pi_combined_lines")

        merged = self._sign_in_with(guest_cart, user)
        assert merged.pk == own_cart.pk
        assert merged.items.get(product=product).quantity == 3

        PaymentSettlementService.handle_payment_succeeded(
            "pi_combined_lines", captured=order.calculate_order_total_amount()
        )

        assert merged.items.get(product=product).quantity == 2

    def test_the_stock_cap_counts_the_units_the_order_holds(self):
        # The guest's checkout took its unit out of stock, so one is left
        # for the shopper's own: their line and the order's together must
        # not be capped to that one, or the settlement would take it.
        product = ProductFactory(num_images=0, num_reviews=0, stock=1)
        user = UserAccountFactory(num_addresses=0)
        own_cart = CartFactory(user=user, num_cart_items=0)
        CartItemFactory(cart=own_cart, product=product, quantity=1)
        guest_cart = CartFactory(user=None, num_cart_items=0)
        CartItemFactory(cart=guest_cart, product=product, quantity=1)
        order = _guest_order(guest_cart, product, "pi_capped_merge")

        merged = self._sign_in_with(guest_cart, user)
        assert merged.items.get(product=product).quantity == 2

        PaymentSettlementService.handle_payment_succeeded(
            "pi_capped_merge", captured=order.calculate_order_total_amount()
        )

        assert merged.items.get(product=product).quantity == 1

    def test_the_cap_counts_the_shoppers_own_pending_order_too(self):
        # The shopper checked out 2 online and has not paid yet: their
        # cart still holds the 2, and 1 is left in stock. A guest unit
        # merged in must survive that order's settlement.
        product = ProductFactory(num_images=0, num_reviews=0, stock=1)
        user = UserAccountFactory(num_addresses=0)
        own_cart = CartFactory(user=user, num_cart_items=0)
        CartItemFactory(cart=own_cart, product=product, quantity=2)
        pending = OrderFactory(
            user=user,
            pay_way=PayWayFactory.create_online_payment("stripe"),
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            num_order_items=0,
            payment_id="pi_own_pending",
            metadata={"cart_snapshot": {"cart_uuid": str(own_cart.uuid)}},
        )
        _ordered(pending, product, 2)
        guest_cart = CartFactory(user=None, num_cart_items=0)
        CartItemFactory(cart=guest_cart, product=product, quantity=1)

        merged = self._sign_in_with(guest_cart, user)
        assert merged.items.get(product=product).quantity == 3

        PaymentSettlementService.handle_payment_succeeded(
            "pi_own_pending", captured=pending.calculate_order_total_amount()
        )

        assert merged.items.get(product=product).quantity == 1

    def test_a_settled_order_is_left_where_it_was(self):
        product = ProductFactory(num_images=0, num_reviews=0)
        guest_cart = CartFactory(user=None, num_cart_items=0)
        CartItemFactory(cart=guest_cart, product=product, quantity=1)
        settled = OrderFactory(
            user=None,
            pay_way=PayWayFactory.create_online_payment("stripe"),
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            num_order_items=0,
            metadata={"cart_snapshot": {"cart_uuid": str(guest_cart.uuid)}},
        )

        self._sign_in_with(guest_cart, UserAccountFactory(num_addresses=0))

        settled.refresh_from_db()
        assert settled.metadata["cart_snapshot"]["cart_uuid"] == str(
            guest_cart.uuid
        )


@pytest.mark.django_db(transaction=True)
class TestASettlementWaitingOnTheMerge:
    """The settlement read the order's guest cart before the sign-in merge
    committed and waited for its lock; the merge deleted that cart and moved
    the order. The settlement follows the order to the merged cart instead
    of settling with no cart (real commits on real connections)."""

    def test_the_settlement_follows_the_order_to_the_merged_cart(self):

        product = ProductFactory(num_images=0, num_reviews=0)
        guest_cart = CartFactory(user=None, num_cart_items=0)
        CartItemFactory(cart=guest_cart, product=product, quantity=1)
        order = _guest_order(guest_cart, product, "pi_settle_beside_merge")
        total = order.calculate_order_total_amount()
        user = UserAccountFactory(num_addresses=0)
        failures: list[BaseException] = []

        with transaction.atomic():
            merged = _sign_in_with(guest_cart, user)
            settling = in_thread(
                lambda: PaymentSettlementService.handle_payment_succeeded(
                    "pi_settle_beside_merge", captured=total
                ),
                failures,
            )
            wait_for_a_blocked_backend(timeout=10)
        settling.finish(timeout=30)

        assert not failures, failures
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert not merged.items.filter(product=product).exists()


class TestOfflineOrderClearsCartOnce:
    """#935 B13: an offline order's cart (lines and row) is cleared once
    inside creation under the cart lock already held, with no second
    on_commit clear; an online order keeps its cart until settlement."""

    @staticmethod
    def _checkout_inputs(pay_way):
        user = UserAccountFactory(num_addresses=0)
        cart = CartFactory(user=user, num_cart_items=0)
        product = ProductFactory(
            stock=10,
            price=Money(Decimal("10.00"), "EUR"),
            discount_percent=Decimal(0),
            active=True,
            num_images=0,
            num_reviews=0,
        )
        CartItemFactory(cart=cart, product=product, quantity=2)
        country = CountryFactory()
        enable_rate(country)
        kwargs = priced(
            legal_acceptance=checkout_acceptance(),
            cart=cart,
            shipping_address={
                "first_name": "Maria",
                "last_name": "Papadopoulou",
                "email": "maria@example.com",
                "street": "Ermou",
                "street_number": "1",
                "city": "Athens",
                "zipcode": "10563",
                "country_id": country.alpha_2,
                "phone": "+306900000000",
                "shipping_kind": "home_delivery",
            },
            pay_way=pay_way,
            user=user,
        )
        return cart, product, kwargs

    def test_offline_order_clears_cart_in_creation_without_on_commit_clear(
        self, django_capture_on_commit_callbacks, monkeypatch
    ):
        # The autouse fixture runs on_commit callbacks at once; this test
        # needs them deferred, to see the cart gone before any of them runs.
        monkeypatch.setattr(
            transaction,
            "on_commit",
            lambda func, using=None, robust=False: transaction.get_connection(
                using
            ).on_commit(func, robust),
        )
        pay_way = PayWayFactory(
            settlement=PaySettlement.COURIER_CASH,
            active=True,
            cost=Money(Decimal(0), "EUR"),
            free_threshold=Money(Decimal(0), "EUR"),
        )
        cart, _product, kwargs = self._checkout_inputs(pay_way)

        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            CheckoutService.create_order_from_cart(**kwargs)
            assert not Cart.objects.filter(pk=cart.pk).exists()

        assert callbacks, "creation queues its after-commit work"
        with (
            CaptureQueriesContext(connection) as queries,
            django_capture_on_commit_callbacks(execute=True),
        ):
            for callback in callbacks:
                callback()

        assert not any("cart_cart" in q["sql"] for q in queries)

    def test_online_order_keeps_cart_until_settlement(
        self, django_capture_on_commit_callbacks
    ):
        pay_way = PayWayFactory.create_online_payment("stripe")
        cart, product, kwargs = self._checkout_inputs(pay_way)

        with django_capture_on_commit_callbacks(execute=True):
            order = CheckoutService.create_order_from_cart(**kwargs)

        assert Cart.objects.filter(pk=cart.pk).exists()
        assert cart.items.get(product=product).quantity == 2

        order.payment_id = "pi_b13_online_settle"
        order.save(update_fields=["payment_id"])
        PaymentSettlementService.handle_payment_succeeded(
            "pi_b13_online_settle",
            captured=order.calculate_order_total_amount(),
        )

        assert not Cart.objects.filter(pk=cart.pk).exists()


class TestAnOrderWhoseCartNoLongerHoldsItsLines:
    """The shopper took a line out of the cart after ordering it, and that
    cart is then joined with one that holds the same product. The product
    there is not the order's: its settlement takes the units its own cart
    brought and no more."""

    def test_an_emptied_cart_brings_nothing_to_settle(self):
        product = ProductFactory(num_images=0, num_reviews=0, stock=10)
        user = UserAccountFactory(num_addresses=0)
        own_cart = CartFactory(user=user, num_cart_items=0)
        CartItemFactory(cart=own_cart, product=product, quantity=1)
        guest_cart = Cart.objects.create(user=None)
        order = _guest_order(guest_cart, product, "pi_emptied")

        merged = _sign_in_with(guest_cart, user)
        PaymentSettlementService.handle_payment_succeeded(
            "pi_emptied", captured=order.calculate_order_total_amount()
        )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert merged.items.get(product=product).quantity == 1

    def test_a_product_added_anew_after_the_merge_stays(self):
        product = ProductFactory(num_images=0, num_reviews=0, stock=10)
        guest_cart = Cart.objects.create(user=None)
        order = _guest_order(guest_cart, product, "pi_added_anew")

        merged = _sign_in_with(guest_cart, UserAccountFactory(num_addresses=0))
        CartItemFactory(cart=merged, product=product, quantity=1)
        PaymentSettlementService.handle_payment_succeeded(
            "pi_added_anew", captured=order.calculate_order_total_amount()
        )

        assert merged.items.get(product=product).quantity == 1

    def test_only_the_units_left_in_the_orders_cart_are_taken(self):
        kept = ProductFactory(num_images=0, num_reviews=0, stock=10)
        removed = ProductFactory(num_images=0, num_reviews=0, stock=10)
        user = UserAccountFactory(num_addresses=0)
        own_cart = CartFactory(user=user, num_cart_items=0)
        CartItemFactory(cart=own_cart, product=kept, quantity=4)
        CartItemFactory(cart=own_cart, product=removed, quantity=4)
        guest_cart = Cart.objects.create(user=None)
        CartItemFactory(cart=guest_cart, product=kept, quantity=1)
        order = _guest_order(guest_cart, removed, "pi_partly_brought")
        _ordered(order, kept, 3)

        merged = _sign_in_with(guest_cart, user)
        PaymentSettlementService.handle_payment_succeeded(
            "pi_partly_brought", captured=order.calculate_order_total_amount()
        )

        # 4 and the guest's 1, less that 1; and the 4 the order never had.
        assert dict(merged.items.values_list("product_id", "quantity")) == {
            kept.pk: 4,
            removed.pk: 4,
        }

    def test_what_was_brought_only_falls_as_the_order_moves_on(self):
        """A link's cart joined with the guest's own, and that with the
        account's: the second merge does not give back what the first
        found missing."""
        product = ProductFactory(num_images=0, num_reviews=0, stock=10)
        link_cart = Cart.objects.create(user=None)
        order = _guest_order(link_cart, product, "pi_moved_twice")
        guest_cart = Cart.objects.create(user=None)
        CartItemFactory(cart=guest_cart, product=product, quantity=2)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        CartService(request=request).merge_carts(link_cart, guest_cart)

        merged = _sign_in_with(guest_cart, UserAccountFactory(num_addresses=0))
        PaymentSettlementService.handle_payment_succeeded(
            "pi_moved_twice", captured=order.calculate_order_total_amount()
        )

        assert merged.items.get(product=product).quantity == 2

    def test_the_accounts_own_order_leaves_the_guests_product(self):
        """The other way round: the account ordered and emptied its cart,
        and the guest cart merged into it brings the product anew."""
        product = ProductFactory(num_images=0, num_reviews=0, stock=10)
        user = UserAccountFactory(num_addresses=0)
        own_cart = CartFactory(user=user, num_cart_items=0)
        order = _guest_order(own_cart, product, "pi_own_emptied")
        Order.objects.filter(pk=order.pk).update(user=user)
        guest_cart = Cart.objects.create(user=None)
        CartItemFactory(cart=guest_cart, product=product, quantity=1)

        merged = _sign_in_with(guest_cart, user)
        PaymentSettlementService.handle_payment_succeeded(
            "pi_own_emptied", captured=order.calculate_order_total_amount()
        )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert merged.items.get(product=product).quantity == 1


@pytest.mark.django_db(transaction=True)
class TestAnOrderThatKeepsMoving:
    """Merges that each commit, on a connection of their own, after the
    settlement read which cart the order names and before it locks it."""

    @staticmethod
    def _merges_between_read_and_lock(monkeypatch, carts: list[Cart]) -> None:
        moves = iter(pairwise(carts))
        lock = cart_clear._lock_cart_named_by

        def merged_before_the_lock(user_id, metadata):
            if (move := next(moves, None)) is not None:
                request = RequestFactory().get("/")
                request.user = AnonymousUser()
                failures: list[BaseException] = []
                in_thread(
                    lambda: CartService(request=request).merge_carts(*move),
                    failures,
                ).finish(timeout=30)
                assert not failures, failures
            return lock(user_id, metadata)

        monkeypatch.setattr(
            cart_clear, "_lock_cart_named_by", merged_before_the_lock
        )

    @staticmethod
    def _paid_event(order: Order) -> SimpleNamespace:
        total = order.calculate_order_total_amount()
        return SimpleNamespace(
            id="evt_kept_moving",
            data={
                "object": {
                    "id": order.payment_id,
                    "amount_received": int(total.amount * 100),
                    "currency": str(total.currency).lower(),
                    "metadata": {},
                }
            },
        )

    @pytest.mark.parametrize("moves", [1, 2, 3, 5])
    def test_the_settlement_follows_every_move(self, monkeypatch, moves):
        product = ProductFactory(num_images=0, num_reviews=0, stock=10)
        carts = [Cart.objects.create(user=None) for _ in range(moves + 1)]
        CartItemFactory(cart=carts[0], product=product, quantity=1)
        CartItemFactory(cart=carts[-1], product=product, quantity=2)
        order = _guest_order(carts[0], product, "pi_kept_moving")
        self._merges_between_read_and_lock(monkeypatch, carts)

        PaymentSettlementService.handle_payment_succeeded(
            "pi_kept_moving", captured=order.calculate_order_total_amount()
        )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert list(Cart.objects.values_list("pk", flat=True)) == [carts[-1].pk]
        assert carts[-1].items.get(product=product).quantity == 2

    def test_out_of_time_it_writes_nothing_and_the_redelivery_settles(
        self, monkeypatch, settings
    ):
        product = ProductFactory(num_images=0, num_reviews=0, stock=10)
        carts = [Cart.objects.create(user=None) for _ in range(3)]
        CartItemFactory(cart=carts[0], product=product, quantity=1)
        order = _guest_order(carts[0], product, "pi_out_of_time")
        event = self._paid_event(order)
        self._merges_between_read_and_lock(monkeypatch, carts)
        in_time = settings.DB_STATEMENT_TIMEOUT_MS

        settings.DB_STATEMENT_TIMEOUT_MS = 0
        with (
            pytest.raises(cart_clear.CartKeptMovingError) as raised,
            transaction.atomic(),
        ):
            handle_stripe_payment_succeeded(sender=None, event=event)

        assert isinstance(raised.value, TRANSIENT_ERRORS)
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert not already_processed(order, event.id)

        settings.DB_STATEMENT_TIMEOUT_MS = in_time
        with transaction.atomic():
            handle_stripe_payment_succeeded(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert not CartItem.objects.filter(product=product).exists()
