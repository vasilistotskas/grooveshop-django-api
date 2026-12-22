"""An earlier order nobody can decide soon does not block its cart (#694).

A changed checkout waits for the earlier order's payment only while the
answer is due soon. An order whose charge the store has to review, one
paid by a method that takes days, and one still undecided after the sweep
that should have decided it are left alone: never canceled, and the new
order is placed beside them, with a note for staff on both.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from cart.models.item import CartItem
from cart.services import CartService
from order.checkout.service import CheckoutService
from order.enum.landed_payment import LandedPayment
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import (
    CartNotReadyError,
    InvalidCouponError,
    PaymentInProgressError,
)
from order.models.history import OrderHistory
from order.models.order import (
    AMOUNT_MISMATCH_FLAG,
    PAYMENT_SUBMITTED_KEY,
    Order,
)
from order.payments import payment_hold
from order.payments.service import PaymentSettlementService
from order.payments.stripe_settlement import settle_landed_payment
from order.tasks.periodic import auto_cancel_stuck_pending_orders
from order.webhooks.stripe.checkout import handle_stripe_checkout_completed
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from promotion.coupons import CouponService
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionCodeFactory, PromotionFactory
from scheduler.models import PeriodicTask
from tests.utils.guest_checkout import STOCK, GuestCheckout
from tests.utils.viva import FakeVivaApi

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

LINK = "1111222233334444"


def _with_link(order: Order) -> Order:
    order.metadata["viva_order_codes"] = [LINK]
    order.payment_hold_expires_at = timezone.now() + timedelta(minutes=20)
    order.save(update_fields=["metadata", "payment_hold_expires_at"])
    return order


def _overdue(order: Order, **fields) -> None:
    """Move *order* back past its hold limit, the grace and the sweep."""
    past = timezone.now() - (
        payment_hold.max_hold_window()
        + payment_hold.grace_window()
        + timedelta(minutes=16)
    )
    Order.objects.filter(pk=order.pk).update(
        created_at=past, payment_hold_expires_at=past, **fields
    )


def _sweep(state: str, settings) -> None:
    """The sweep of unpaid orders: on, switched off or not declared."""
    PeriodicTask.objects.create(
        name=payment_hold.SWEEP_ENTRY, enabled=state != "switched off"
    )
    if state == "not declared":
        settings.CELERY_BEAT_SCHEDULE = {
            name: entry
            for name, entry in settings.CELERY_BEAT_SCHEDULE.items()
            if name != payment_hold.SWEEP_ENTRY
        }


def _unpaid() -> list[int]:
    return list(
        Order.objects.holding_stock_for_online_payment()
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _notes(order: Order) -> list[str]:
    return [
        row.new_value["note"]
        for row in OrderHistory.objects.filter(order=order, change_type="NOTE")
    ]


def _flag(order: Order) -> None:
    order.metadata[AMOUNT_MISMATCH_FLAG] = {"expected_amount": "1"}
    order.save(update_fields=["metadata"])


class TestItIsLeftAlone:
    @pytest.mark.parametrize(
        "why", ["amount flagged", "unreadable for good", "processing for good"]
    )
    @pytest.mark.parametrize("change", [{}, {"street": "Stadiou"}])
    def test_and_the_new_order_is_placed_beside_it(self, why, change):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order())
        if why == "amount flagged":
            _flag(earlier)
        elif why == "unreadable for good":
            _overdue(earlier)
        else:
            _overdue(earlier, payment_status=PaymentStatus.PROCESSING)

        # Nobody asks Viva: it knows no such payment order.
        with FakeVivaApi() as viva:
            new = checkout.order(**change)

        assert viva.sent == []
        assert _unpaid() == [earlier.pk, new.pk]
        assert checkout.stock() == STOCK - 2, "its units are its own"
        assert (
            f"The customer placed order {new.pk} from the same cart while the "
            "payment of this one was undecided. Check that they do not pay "
            "for both."
        ) in _notes(earlier)
        assert (
            f"Placed while the payment of order {earlier.pk}, from the same "
            "cart, was undecided. Check that the customer does not pay for "
            "both."
        ) in _notes(new)

    @pytest.mark.parametrize(
        "payment_status", [PaymentStatus.PENDING, PaymentStatus.PROCESSING]
    )
    @pytest.mark.parametrize("sweep", ["on", "switched off", "not declared"])
    def test_not_while_the_answer_is_due(self, sweep, payment_status, settings):
        """Its hold limit and the grace end at 31 past. The sweep that
        decides it runs at 45; with none, nothing is left to wait for."""
        _sweep(sweep, settings)
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order())
        limit = payment_hold.max_hold_window() + payment_hold.grace_window()
        quarter = timezone.now().replace(minute=30, second=0, microsecond=0)
        Order.objects.filter(pk=earlier.pk).update(
            created_at=quarter - limit + timedelta(minutes=1),
            payment_hold_expires_at=quarter - timedelta(minutes=30),
            payment_status=payment_status,
        )
        due = quarter + timedelta(minutes=15 if sweep == "on" else 1)

        def order_at(now):
            with (
                patch(
                    "order.payments.payment_hold.timezone.now",
                    return_value=now,
                ),
                FakeVivaApi(by_order_code={LINK: (500, "error")}),
            ):
                return checkout.order(street="Stadiou")

        with pytest.raises(PaymentInProgressError):
            order_at(due - timedelta(seconds=1))
        assert _unpaid() == [earlier.pk]

        new = order_at(due + timedelta(seconds=1))
        assert _unpaid() == [earlier.pk, new.pk]

    @pytest.mark.parametrize("sweep", ["switched off", "not declared"])
    def test_not_while_it_can_be_paid_with_no_sweep(self, sweep, settings):
        """The same checkout resumes it, a changed one replaces it."""
        _sweep(sweep, settings)
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order())

        assert checkout.order().pk == earlier.pk
        # Viva's state 0: the link is pending.
        with FakeVivaApi(payment_orders={LINK: 0}) as viva:
            new = checkout.order(street="Stadiou")

        assert viva.canceled_payment_orders == [LINK]
        assert _unpaid() == [new.pk]
        earlier.refresh_from_db()
        assert earlier.status == OrderStatus.CANCELED

    def test_what_it_used_stays_used(self):
        """It may still be paid, so its coupon is not the new order's."""
        Setting.objects.update_or_create(
            name="PROMOTIONS_ENABLED",
            defaults={"value_type": "bool", "value_bool": True},
        )
        checkout = GuestCheckout()
        promotion = PromotionFactory(
            trigger=PromotionTrigger.CODE,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=1,
            usage_limit_per_customer=1,
        )
        code = PromotionCodeFactory(promotion=promotion)
        CouponService.apply(checkout.cart, code.code)
        _flag(checkout.order())

        with pytest.raises(InvalidCouponError):
            checkout.order(street="Stadiou")

    def test_it_counts_towards_the_customers_limit(self):
        Setting.objects.update_or_create(
            name="ORDER_MAX_UNPAID_ONLINE_ORDERS",
            defaults={"value_type": "int", "value_int": 2},
        )
        checkout = GuestCheckout()
        first = checkout.order()
        _flag(first)
        second = checkout.order(street="Stadiou")

        third = checkout.order(street="Panepistimiou")

        assert _unpaid() == [first.pk, third.pk]
        second.refresh_from_db()
        assert second.status == OrderStatus.CANCELED


class TestASlowPayment:
    """A bank debit: the buyer submitted it, and it lands or fails in days."""

    @pytest.fixture(autouse=True)
    def _credentials(self):
        with patch(
            "order.payments.stripe_provider.tenant_credentials"
            ".stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy",
                "publishable_key": "pk_test_dummy",
                "live_mode": False,
            },
        ):
            yield

    def _order(self, checkout) -> Order:
        self.stripe = PayWayFactory.create_online_payment("stripe")
        order = checkout.order(pay_way=self.stripe)
        order.metadata["stripe_checkout_session_id"] = "cs_1"
        order.payment_hold_expires_at = timezone.now() + timedelta(minutes=20)
        order.save(update_fields=["metadata", "payment_hold_expires_at"])
        return order

    @staticmethod
    def _completed(
        order: Order,
        *,
        event_id="evt_1",
        payment_status="unpaid",
        amount=0,
    ) -> None:
        """``checkout.session.completed`` of the session ``cs_1``."""
        handle_stripe_checkout_completed(
            sender=None,
            event=SimpleNamespace(
                id=event_id,
                data={
                    "object": {
                        "id": "cs_1",
                        "payment_status": payment_status,
                        "payment_intent": "pi_1",
                        "amount_total": amount,
                        "currency": "eur",
                        "metadata": {"order_id": str(order.pk)},
                    }
                },
            ),
        )

    @staticmethod
    def _add_a_line(checkout) -> CartItem:
        return CartItem.objects.create(
            cart=checkout.cart,
            product=ProductFactory(
                stock=5, active=True, num_images=0, num_reviews=0
            ),
            quantity=1,
        )

    def test_takes_its_lines_off_the_cart_and_blocks_nothing(self):
        checkout = GuestCheckout()
        earlier = self._order(checkout)
        extra = self._add_a_line(checkout)

        self._completed(earlier)

        assert list(checkout.cart.items.all()) == [extra]
        assert CartService.orders_awaiting_on(checkout.cart) == []
        earlier.refresh_from_db()
        assert PAYMENT_SUBMITTED_KEY in earlier.metadata
        assert earlier.payment_status == PaymentStatus.PENDING
        new = checkout.order(pay_way=self.stripe)
        assert _unpaid() == [earlier.pk, new.pk]
        assert [line.product_id for line in new.items.all()] == [
            extra.product_id
        ]

    def test_that_lands_takes_nothing_more_off_the_cart(self):
        """The shopper bought the same product again meanwhile."""
        checkout = GuestCheckout()
        earlier = self._order(checkout)
        extra = self._add_a_line(checkout)
        self._completed(earlier)
        CartItem.objects.create(
            cart=checkout.cart, product=checkout.product, quantity=1
        )
        Order.objects.filter(pk=earlier.pk).update(payment_id="pi_1")

        PaymentSettlementService.handle_payment_succeeded(
            "pi_1", captured=earlier.calculate_order_total_amount()
        )

        earlier.refresh_from_db()
        assert earlier.is_paid
        assert set(
            checkout.cart.items.values_list("product_id", flat=True)
        ) == {extra.product_id, checkout.product.pk}

    def test_found_by_the_new_checkout_is_recorded(self):
        """Its webhook has not come: the lines leave the cart now, so the
        shopper is told the cart is empty rather than sold them twice."""
        checkout = GuestCheckout()
        earlier = self._order(checkout)
        request = checkout.request(pay_way=self.stripe, street="Stadiou")
        ended = []
        client = SimpleNamespace(
            v1=SimpleNamespace(
                checkout=SimpleNamespace(
                    sessions=SimpleNamespace(
                        retrieve=lambda _ref, params: SimpleNamespace(
                            status="complete",
                            payment_status="unpaid",
                            payment_intent=SimpleNamespace(status="processing"),
                        ),
                        expire=ended.append,
                    )
                )
            )
        )

        with (
            patch.object(stripe, "StripeClient", return_value=client),
            pytest.raises(CartNotReadyError),
        ):
            CheckoutService.create_order_from_cart(**request)

        assert ended == []
        earlier.refresh_from_db()
        assert PAYMENT_SUBMITTED_KEY in earlier.metadata
        assert _unpaid() == [earlier.pk]

    @pytest.mark.parametrize(
        ("intent", "canceled"),
        [("processing", False), ("requires_payment_method", True)],
    )
    def test_is_still_the_sweeps_to_decide(self, intent, canceled):
        """Kept while it is in flight, canceled once it failed."""
        checkout = GuestCheckout()
        earlier = self._order(checkout)
        self._completed(earlier)
        _overdue(earlier)

        with patch.object(
            stripe.checkout.Session,
            "retrieve",
            return_value=SimpleNamespace(
                id="cs_1",
                status="complete",
                payment_status="unpaid",
                payment_intent=SimpleNamespace(id="pi_1", status=intent),
            ),
        ):
            auto_cancel_stuck_pending_orders()

        earlier.refresh_from_db()
        assert (earlier.status == OrderStatus.CANCELED) is canceled

    def test_the_webhook_twice_leaves_one_note(self):
        checkout = GuestCheckout()
        earlier = self._order(checkout)

        self._completed(earlier)
        self._completed(earlier, event_id="evt_2")

        assert sum("takes days" in note for note in _notes(earlier)) == 1
        earlier.refresh_from_db()
        assert earlier.metadata[PAYMENT_SUBMITTED_KEY]["session_id"] == "cs_1"

    # The debit of ``cs_1`` failed and the buyer opened ``cs_2``, which can
    # still be paid: a late answer about ``cs_1`` says nothing of it.

    @staticmethod
    def _reopen(order: Order) -> None:
        order.refresh_from_db()
        order.metadata["stripe_checkout_session_id"] = "cs_2"
        order.payment_status = PaymentStatus.FAILED
        order.save(update_fields=["metadata", "payment_status"])

    @staticmethod
    def _session(status, payment_status, intent):
        return SimpleNamespace(
            id="cs_1",
            status=status,
            payment_status=payment_status,
            payment_intent=SimpleNamespace(id="pi_1", status=intent),
        )

    def _assert_not_marked(self, checkout, order) -> None:
        order.refresh_from_db()
        assert PAYMENT_SUBMITTED_KEY not in order.metadata
        assert order.payment_status == PaymentStatus.FAILED
        assert [item.pk for item in checkout.cart.items.all()] == [
            checkout.item.pk
        ]
        assert not any("takes days" in note for note in _notes(order))

    def test_the_webhook_of_an_older_session_marks_nothing(self):
        checkout = GuestCheckout()
        earlier = self._order(checkout)
        self._reopen(earlier)

        self._completed(earlier)

        self._assert_not_marked(checkout, earlier)
        assert "evt_1" in str(earlier.metadata), "the event is processed"

    def test_an_older_session_paid_late_still_settles_the_order(self):
        checkout = GuestCheckout()
        earlier = self._order(checkout)
        self._reopen(earlier)
        total = earlier.calculate_order_total_amount()

        self._completed(
            earlier, payment_status="paid", amount=int(total.amount * 100)
        )

        earlier.refresh_from_db()
        assert earlier.is_paid
        assert earlier.payment_id == "pi_1"

    def test_the_sweep_reading_while_a_link_is_opened_marks_nothing(self):
        checkout = GuestCheckout()
        earlier = self._order(checkout)

        def retrieve(*_args, **_kwargs):
            self._reopen(Order.objects.get(pk=earlier.pk))
            return self._session("complete", "unpaid", "processing")

        with patch.object(stripe.checkout.Session, "retrieve", retrieve):
            landed = settle_landed_payment(earlier)

        assert landed == LandedPayment.UNSETTLED
        self._assert_not_marked(checkout, earlier)

    def test_a_checkout_reading_while_a_link_is_opened_ends_that_link(self):
        """The reading was of ``cs_1``: the next round reads ``cs_2``."""
        checkout = GuestCheckout()
        earlier = self._order(checkout)
        sessions = {"cs_1": self._session("complete", "unpaid", "processing")}

        def retrieve(reference, params):
            if reference == "cs_1" and "cs_2" not in sessions:
                self._reopen(Order.objects.get(pk=earlier.pk))
                sessions["cs_2"] = self._session("open", "unpaid", "")
            return sessions[reference]

        def expire(reference):
            sessions[reference].status = "expired"

        client = SimpleNamespace(
            v1=SimpleNamespace(
                checkout=SimpleNamespace(
                    sessions=SimpleNamespace(retrieve=retrieve, expire=expire)
                )
            )
        )

        with patch.object(stripe, "StripeClient", return_value=client):
            new = checkout.order(pay_way=self.stripe, street="Stadiou")

        assert sessions["cs_2"].status == "expired"
        assert _unpaid() == [new.pk]
        earlier.refresh_from_db()
        assert earlier.status == OrderStatus.CANCELED
        assert PAYMENT_SUBMITTED_KEY not in earlier.metadata


def test_the_charge_flagged_is_never_canceled_later_either():
    """Neither the replacement of the order placed beside it nor a third
    checkout touches it."""
    checkout = GuestCheckout()
    flagged = checkout.order()
    _flag(flagged)
    checkout.order(street="Stadiou")

    checkout.order(street="Panepistimiou")

    flagged.refresh_from_db()
    assert flagged.status == OrderStatus.PENDING
    assert flagged.calculate_order_total_amount() > Money(0, "EUR")
