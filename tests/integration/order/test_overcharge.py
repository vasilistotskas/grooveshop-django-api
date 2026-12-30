"""A second successful payment on one order is an overcharge, and says so.

Two verified Viva payments could land on one order (the shopper pays on two
checkout codes, or on two tabs). Each was booked as a CHARGE, which is
right: the money moved. But the webhook then overwrote ``Order.payment_id``
with the second transaction and answered success, and nothing compared what
the ledger holds with what the order is for, so the customer was charged
twice and nobody was told.

``LedgerEntries.record_charge`` is the one writer of a provider charge. It
stamps ``Order.overcharged_at`` when the ledger holds more than the order
owes, sends one ops email, and a refund of the excess clears the stamp. The
first ``payment_id`` is kept. Nothing is refunded automatically.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import Mock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.db.models import Sum
from django.test import RequestFactory
from django.utils import timezone
from djmoney.money import Money
from djstripe.models import Event

from order.admin.order import OrderAdmin
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.models.credit_allocation import CreditAllocation
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_binding import PaymentPurpose, binding_metadata
from order.payments.payment_ledger import PaymentLedger
from order.payments.payment_review import PaymentReviewService
from order.payments.viva_settlement import handle_payment_created
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.webhooks.stripe.checkout import handle_stripe_checkout_completed
from order.webhooks.stripe.disputes import handle_stripe_dispute_closed
from order.webhooks.stripe.payments import handle_stripe_payment_succeeded
from order.webhooks.stripe.refunds import (
    handle_stripe_refund_failed,
    handle_stripe_refund_made,
)
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.settlement import locked_cart
from tests.utils.stripe_refunds import FakeStripeRefunds, refund_event
from tests.utils.viva import verified_payment
from user.factories import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("refund_states"),
]

OWED = Decimal("40.00")


def _order(**extra) -> Order:
    """A pending online order that owes exactly ``OWED``."""
    order = OrderFactory.create(
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        shipping_price=Money(0, "EUR"),
        metadata={"viva_order_codes": ["OC1", "OC2"]},
        **extra,
    )
    order.items.create(
        product=ProductFactory(stock=10, num_images=0, num_reviews=0),
        price=Money(OWED, "EUR"),
        quantity=1,
    )
    Order.objects.filter(pk=order.pk).update(
        amount_due=Money(OWED, "EUR"),
        payment_id=extra.get("payment_id", ""),
    )
    order.refresh_from_db()
    assert order.calculate_order_total_amount().amount == OWED
    return order


def _viva(order, transaction_id, order_code="OC1"):
    """Deliver a verified Viva payment-created event for *order*."""
    with (
        patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(
                PaymentStatus.COMPLETED,
                verified_payment(order, order_code),
            ),
        ),
        patch("order.signals.handlers.dispatch_on_commit"),
        patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ),
    ):
        handle_payment_created(
            order, {"StatusId": "F"}, transaction_id, cart=locked_cart(order)
        )
    order.refresh_from_db()


def _stripe_checkout(order, payment_intent_id, session_id):
    event = type(
        "Event",
        (),
        {
            "id": f"evt_{session_id}",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": session_id,
                    "payment_intent": payment_intent_id,
                    "payment_status": "paid",
                    "amount_total": int(OWED * 100),
                    "currency": "eur",
                    "metadata": {"order_id": str(order.id)},
                }
            },
        },
    )()
    with patch(
        "shipping.services.ShippingService.dispatch_create_shipment_task"
    ):
        handle_stripe_checkout_completed(sender=None, event=event)
    order.refresh_from_db()


def _intent_succeeded(payment_intent_id, metadata):
    """Deliver ``payment_intent.succeeded`` alone (no checkout-session
    event), for an intent carrying *metadata*."""
    event = Mock(spec=Event)
    event.id = f"evt_{payment_intent_id}"
    event.type = "payment_intent.succeeded"
    event.data = {
        "object": {
            "id": payment_intent_id,
            "amount": int(OWED * 100),
            "amount_received": int(OWED * 100),
            "currency": "eur",
            "metadata": metadata,
        }
    }
    with (
        patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ),
        patch("order.webhooks.stripe.payments.record_stripe_fee_for_intent"),
    ):
        handle_stripe_payment_succeeded(sender=None, event=event)


def _alerts(send_email):
    return [
        c for c in send_email.call_args_list if c.args[0] == "ops.overcharged"
    ]


@pytest.fixture
def send_email():
    with patch("emails.send.send_email") as mocked:
        yield mocked


class TestTwoVivaPaymentsOnOneOrder:
    def test_the_second_payment_flags_the_order_and_keeps_the_first_id(
        self, send_email
    ):
        order = _order()

        _viva(order, "viva_txn_a", "OC1")
        assert order.payment_id == "viva_txn_a"
        assert order.overcharged_at is None

        _viva(order, "viva_txn_b", "OC2")

        assert order.payment_id == "viva_txn_a"
        assert order.overcharged_at is not None
        assert PaymentLedger.captured(order) == OWED * 2
        assert len(_alerts(send_email)) == 1
        notes = OrderHistory.objects.filter(order=order, change_type="NOTE")
        assert any("viva_txn_b" in str(n.new_value) for n in notes)

    def test_a_redelivery_does_not_alert_twice(self, send_email):
        order = _order()
        _viva(order, "viva_txn_a", "OC1")
        _viva(order, "viva_txn_b", "OC2")

        _viva(order, "viva_txn_b", "OC2")
        _viva(order, "viva_txn_a", "OC1")

        assert len(_alerts(send_email)) == 1
        assert order.payment_id == "viva_txn_a"

    def test_the_alert_names_the_excess(self, send_email):
        order = _order()
        _viva(order, "viva_txn_a", "OC1")
        _viva(order, "viva_txn_b", "OC2")

        [call] = _alerts(send_email)
        alert = call.args[1]
        assert alert.order_id == order.id
        assert alert.payment_id == "viva_txn_b"
        assert alert.excess == Money(OWED, "EUR")

    def test_a_single_payment_is_not_an_overcharge(self, send_email):
        order = _order()

        _viva(order, "viva_txn_a", "OC1")

        assert order.overcharged_at is None
        assert _alerts(send_email) == []


class TestTwoStripePaymentsOnOneOrder:
    def test_the_second_checkout_flags_the_order_and_keeps_the_first_id(
        self, send_email
    ):
        order = _order()

        _stripe_checkout(order, "pi_first", "cs_first")
        assert order.payment_id == "pi_first"

        _stripe_checkout(order, "pi_second", "cs_second")

        assert order.payment_id == "pi_first"
        assert order.overcharged_at is not None
        assert len(_alerts(send_email)) == 1


class TestAnIntentTheOrderNoLongerNames:
    """``payment_intent.succeeded`` finds the order by ``payment_id``; an
    intent created for the order but no longer named on it is found by what
    the server wrote on it, and only then."""

    def test_a_second_bound_intent_is_booked_and_flagged(self, send_email):
        order = _order(payment_id="pi_first")
        _intent_succeeded(
            "pi_first", binding_metadata(PaymentPurpose.ORDER, order.uuid)
        )
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED

        _intent_succeeded(
            "pi_second", binding_metadata(PaymentPurpose.ORDER, order.uuid)
        )

        order.refresh_from_db()
        assert order.payment_id == "pi_first"
        assert order.overcharged_at is not None
        assert PaymentLedger.captured(order) == OWED * 2
        assert len(_alerts(send_email)) == 1

    def test_a_redelivery_of_the_second_intent_alerts_once(self, send_email):
        order = _order(payment_id="pi_first")
        bound = binding_metadata(PaymentPurpose.ORDER, order.uuid)
        _intent_succeeded("pi_first", bound)
        _intent_succeeded("pi_second", bound)

        _intent_succeeded("pi_second", bound)

        assert len(_alerts(send_email)) == 1
        assert order.payment_transactions.count() == 2

    def test_an_older_intent_paid_after_another_settles_the_order(
        self, send_email
    ):
        order = _order(payment_id="pi_newer")

        _intent_succeeded(
            "pi_older", binding_metadata(PaymentPurpose.ORDER, order.uuid)
        )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.payment_id == "pi_older"
        assert order.overcharged_at is None
        assert _alerts(send_email) == []

    @pytest.mark.parametrize(
        "forge",
        [
            # The retired payment-first purpose binds nothing.
            {"purpose": "cart"},
            {"purpose": PaymentPurpose.GIFT_CARD.value},
            {"tenant_schema": "another_store"},
            {"subject": "not-a-uuid"},
            {"subject": "00000000-0000-4000-8000-000000000000"},
        ],
    )
    def test_metadata_that_does_not_bind_the_order_books_nothing(
        self, send_email, forge
    ):
        order = _order(payment_id="pi_first")
        metadata = {
            **binding_metadata(PaymentPurpose.ORDER, order.uuid),
            **forge,
        }

        _intent_succeeded("pi_other", metadata)

        order.refresh_from_db()
        assert order.payment_transactions.count() == 0
        assert order.payment_status == PaymentStatus.PENDING
        assert _alerts(send_email) == []


class TestEventsOnTheSecondIntent:
    """An order paid twice keeps its FIRST intent as ``payment_id``, so a
    refund, a failed refund or a dispute on the second is found through the
    ledger's CHARGE row, and corrects the flag."""

    @pytest.fixture
    def twice(self, send_email):
        order = _order(payment_id="pi_first")
        bound = binding_metadata(PaymentPurpose.ORDER, order.uuid)
        _intent_succeeded("pi_first", bound)
        _intent_succeeded("pi_second", bound)
        order.refresh_from_db()
        assert order.overcharged_at is not None
        return order

    @staticmethod
    def _event(event_id, event_type, obj):
        event = Mock(spec=Event)
        event.id = event_id
        event.type = event_type
        event.data = {"object": obj}
        return event

    def _refunded(self, refund_id, cents, intent="pi_second"):
        event = refund_event(refund_id, intent, cents)
        with patch(
            "order.webhooks.stripe.payments.tenant_celery.dispatch_on_commit"
        ):
            handle_stripe_refund_made(sender=None, event=event)

    def test_a_refund_of_the_second_reaches_the_ledger_and_clears_the_flag(
        self, twice
    ):
        self._refunded("re_second", int(OWED * 100))

        twice.refresh_from_db()
        second = twice.payment_transactions.get(provider_reference="pi_second")
        assert PaymentLedger.refunded_on(second) == OWED
        assert PaymentLedger.refunded_on(
            twice.payment_transactions.get(provider_reference="pi_first")
        ) == Decimal(0)
        assert twice.overcharged_at is None

    def test_a_failed_refund_of_the_second_reverses_it_and_flags_again(
        self, twice, refund_states
    ):
        self._refunded("re_second", int(OWED * 100))
        refund_states["re_second"] = "failed"
        failed = self._event(
            "evt_refund_failed",
            "refund.failed",
            {
                "id": "re_second",
                "object": "refund",
                "status": "failed",
                "amount": int(OWED * 100),
                "currency": "eur",
                "payment_intent": "pi_second",
                "failure_reason": "expired_or_canceled_card",
            },
        )

        with patch("order.webhooks.stripe.refunds.send"):
            handle_stripe_refund_failed(sender=None, event=failed)

        twice.refresh_from_db()
        assert twice.payment_transactions.filter(
            kind=PaymentTransactionKind.REFUND_REVERSAL
        ).exists()
        assert twice.overcharged_at is not None

    def test_a_lost_dispute_on_the_second_reaches_the_ledger_and_clears(
        self, twice
    ):
        closed = self._event(
            "evt_dispute_closed",
            "charge.dispute.closed",
            {
                "id": "dp_second",
                "charge": "ch_second",
                "payment_intent": "pi_second",
                "reason": "fraudulent",
                "status": "lost",
                "amount": int(OWED * 100),
                "currency": "eur",
            },
        )

        with patch("order.webhooks.stripe.refunds.send"):
            handle_stripe_dispute_closed(sender=None, event=closed)

        twice.refresh_from_db()
        assert twice.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGEBACK,
            charge=twice.payment_transactions.get(
                provider_reference="pi_second"
            ),
        ).exists()
        assert twice.overcharged_at is None

    def test_a_refund_of_a_payment_not_recorded_yet_is_retried_by_stripe(self):
        """The payment's own event may still be on its way: the refund is
        refused (Stripe redelivers it), not lost behind a 200."""
        order = _order(payment_id="pi_unrecorded")

        with pytest.raises(ValueError, match="does not hold yet"):
            self._refunded("re_unrecorded", 1000, "pi_unrecorded")

        assert not order.payment_transactions.filter(
            kind=PaymentTransactionKind.REFUND
        ).exists()


class TestACorrectPaymentIsNeverFlagged:
    """What the order is for is the total every payment path charges, so a
    single correct payment cannot look like an overcharge, whatever the
    order's deductions."""

    def test_a_gift_card_and_loyalty_order_paid_once_is_not_flagged(
        self, send_email
    ):
        order = _order()
        Order.objects.filter(pk=order.pk).update(
            gift_card_amount=Money(Decimal("5.00"), "EUR"),
            loyalty_discount=Money(Decimal("3.00"), "EUR"),
            amount_due=Money(0, "EUR"),
        )
        order.refresh_from_db()
        paid = order.calculate_order_total_amount()
        assert paid.amount == OWED - 8

        LedgerEntries.record_charge(
            order, amount=paid, provider="viva_wallet", reference="viva_ok"
        )

        order.refresh_from_db()
        assert order.overcharged_at is None
        assert _alerts(send_email) == []

    def test_the_admin_no_longer_offers_the_amounts_to_edit(self):

        order = _order()
        order_admin = OrderAdmin(Order, AdminSite())
        request = RequestFactory().get("/")
        request.user = UserAccountFactory.create(admin=True)

        readonly = order_admin.get_readonly_fields(request, order)
        form_fields = order_admin.get_form(request, order).base_fields

        for name in ("shipping_price", "amount_due", "payment_method_fee"):
            assert name in readonly or name not in form_fields
        assert "shipping_price" not in form_fields
        assert "amount_due" not in form_fields


class TestTheFlagFollowsTheLedger:
    def _overcharged(self):
        order = _order()
        _viva(order, "viva_txn_a", "OC1")
        _viva(order, "viva_txn_b", "OC2")
        assert order.overcharged_at is not None
        return order

    def _refund(self, order, amount, reference, *, of="viva_txn_b"):
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE, provider_reference=of
        )
        with patch("emails.send.send_email"):
            RefundBooking.book_refund(
                order,
                charge=charge,
                amount=Money(amount, "EUR"),
                reference=reference,
            )
        order.refresh_from_db()

    def test_refunding_the_excess_clears_it(self):
        order = self._overcharged()

        self._refund(order, OWED, "re_excess")

        assert (
            PaymentLedger.captured(order) - PaymentLedger.refunded(order)
            == OWED
        )
        assert order.overcharged_at is None

    def test_refunding_part_of_the_excess_keeps_it(self):
        order = self._overcharged()

        self._refund(order, Decimal("15.00"), "re_part")

        assert order.overcharged_at is not None

    def test_a_failed_refund_of_the_excess_flags_it_again(self):
        order = self._overcharged()
        self._refund(order, OWED, "re_excess")
        assert order.overcharged_at is None

        charge = order.payment_transactions.get(provider_reference="viva_txn_b")
        with patch("emails.send.send_email"):
            RefundBooking.book_refund_reversal(
                order,
                charge=charge,
                amount=Money(OWED, "EUR"),
                reference="rev_excess",
            )
        order.refresh_from_db()

        assert order.overcharged_at is not None


class TestNormalOrdersAreNeverFlagged:
    @pytest.mark.parametrize("refunded", ["10.00", "25.00", "40.00"])
    def test_partial_and_full_refunds_do_not_flag(self, send_email, refunded):
        order = _order()
        _viva(order, "viva_txn_a", "OC1")
        charge = order.payment_transactions.get()

        RefundBooking.book_refund(
            order,
            charge=charge,
            amount=Money(Decimal(refunded), "EUR"),
            reference="re_normal",
        )
        order.refresh_from_db()

        assert order.overcharged_at is None
        assert _alerts(send_email) == []

    def test_a_charge_within_the_rounding_tolerance_does_not_flag(
        self, send_email
    ):
        order = _order()

        LedgerEntries.record_charge(
            order,
            amount=Money(OWED + Decimal("0.01"), "EUR"),
            provider="viva_wallet",
            reference="viva_cent",
        )

        assert order.overcharged_at is None
        assert _alerts(send_email) == []

    def test_a_charge_on_a_canceled_order_is_the_other_alert(self, send_email):
        order = _order()
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.CANCELED
        )
        order.refresh_from_db()

        LedgerEntries.record_charge(
            order,
            amount=Money(OWED, "EUR"),
            provider="viva_wallet",
            reference="viva_late",
        )
        PaymentReviewService.record_payment_after_cancel(
            order, payment_id="viva_late", payment_method="viva_wallet"
        )

        assert order.overcharged_at is None
        assert _alerts(send_email) == []


@pytest.mark.parametrize(
    ("captured", "refunds"),
    [
        (("40.01",), ("10.00", "30.01")),
        (("40.01",), ("40.01",)),
        (("40.00", "40.00"), ("39.99", "40.01")),
        (("40.00", "40.00"), ("39.99", "0.01", "40.00")),
    ],
    ids=["a-cent-over", "in-one", "duplicate-less-a-cent", "in-three"],
)
def test_a_cent_above_the_order_goes_back_and_owes_no_credit(captured, refunds):
    """One cent is nothing to alert, but the receipt does not hold it: asked
    of the receipt, the last refund was refused."""
    order = _order(pay_way=PayWayFactory.create_online_payment())
    for number, amount in enumerate(captured):
        PaymentTransactionFactory(
            order=order,
            amount=Money(Decimal(amount), "EUR"),
            provider_reference=f"pi_{number}",
        )
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.DELIVERED,
        payment_status=PaymentStatus.COMPLETED,
        payment_method="stripe",
        payment_id="pi_0",
    )
    order.refresh_from_db()

    with FakeStripeRefunds():
        for amount in refunds:
            RefundService.refund_order(
                order, amount=Money(Decimal(amount), "EUR")
            )
            order.refresh_from_db()

    assert PaymentLedger.refunded(order) == sum(map(Decimal, captured))
    assert (
        CreditAllocation.objects.filter(order=order).aggregate(
            total=Sum("goods_claimed")
        )["total"]
        == OWED
    )


def test_the_flag_has_a_moment():
    order = _order()
    _viva(order, "viva_txn_a", "OC1")
    before = timezone.now()
    _viva(order, "viva_txn_b", "OC2")

    assert order.overcharged_at >= before
