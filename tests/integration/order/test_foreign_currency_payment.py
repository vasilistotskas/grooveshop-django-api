"""One currency per order's ledger: a charge in another currency is flagged,
never booked.

Every sum over the ledger adds amounts without converting, so a row in
another currency would be counted as if it were the order's. Only the
account owner can cause one (every intent, session and Viva order we create
carries the order's currency). It is flagged for staff, who refund it from
the provider's dashboard; the provider's later events about it must not
raise (the provider would redeliver forever) and must not book it.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from djmoney.money import Money
from djstripe.models import Event

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import CurrencyMismatchError, PaymentError
from order.factories import OrderFactory
from order.models import OrderHistory
from order.models.order import AMOUNT_MISMATCH_FLAG
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_binding import PaymentPurpose, binding_metadata
from order.payments.service import PaymentSettlementService
from order.refunds.service import RefundService
from order.webhooks.stripe.disputes import handle_stripe_dispute_closed
from order.webhooks.stripe.refunds import (
    handle_stripe_refund_failed,
    handle_stripe_refund_made,
)
from order.webhooks.unbooked_payment import payment_left_unbooked
from order.webhooks.viva import verification
from order.webhooks.viva.reversals import _viva_charge_for
from pay_way.factories import PayWayFactory
from tests.utils.stripe_refunds import refund_event

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("refund_states"),
]

PI = "pi_usd_1"


def _flagged_order():
    """An order a USD intent paid: flagged, nothing booked."""
    order = OrderFactory(
        num_order_items=2,
        payment_id=PI,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        metadata={},
    )
    owed = order.calculate_order_total_amount()
    with patch("emails.send.send_email"):
        PaymentSettlementService.handle_payment_succeeded(
            PI, captured=Money(owed.amount, "USD")
        )
    order.refresh_from_db()
    return order


def _notes(order):
    return [
        h.new_value["note"]
        for h in OrderHistory.objects.filter(order=order, change_type="NOTE")
    ]


def _dispute_event(status="lost"):
    event = Mock(spec=Event)
    event.id = "evt_dp_usd"
    event.type = "charge.dispute.closed"
    event.data = {
        "object": {
            "id": "dp_usd_1",
            "charge": "ch_usd_1",
            "payment_intent": PI,
            "reason": "fraudulent",
            "status": status,
            "amount": 2000,
            "currency": "usd",
        }
    }
    return event


class TestTheLedgerKeepsOneCurrency:
    def test_a_row_in_another_currency_is_refused(self):
        order = OrderFactory(num_order_items=0)

        with pytest.raises(CurrencyMismatchError) as caught:
            LedgerEntries.record_charge(
                order,
                amount=Money(10, "USD"),
                provider="stripe",
                reference="pi_direct",
            )

        assert "USD" in str(caught.value)
        assert not order.payment_transactions.exists()

    def test_a_paid_foreign_intent_books_nothing_and_flags_the_order(self):
        order = _flagged_order()

        assert order.payment_status == PaymentStatus.PENDING
        assert AMOUNT_MISMATCH_FLAG in order.metadata
        assert not order.payment_transactions.exists()
        assert payment_left_unbooked(order, PI)

    def test_a_foreign_capture_is_never_read_into_the_ledger(self):
        order = OrderFactory(num_order_items=0, payment_id=PI)
        provider = Mock()
        provider.get_payment_status.return_value = (
            PaymentStatus.COMPLETED,
            {"amount": 10, "currency": "USD"},
        )

        with (
            patch(
                "order.payments.payment.get_payment_provider",
                return_value=provider,
            ),
            patch(
                "order.payments.payment.get_payment_provider_class"
            ) as provider_class,
            pytest.raises(CurrencyMismatchError) as caught,
        ):
            provider_class.return_value.captured.return_value = True
            LedgerEntries.ensure_charge(
                order, provider_code="stripe", payment_id=PI
            )

        assert isinstance(caught.value, PaymentError)
        assert "dashboard" in str(caught.value)
        assert not order.payment_transactions.exists()


class TestTheProvidersLaterEventsAboutIt:
    def test_a_dashboard_refund_is_noted_not_booked_and_does_not_raise(self):
        order = _flagged_order()

        handle_stripe_refund_made(
            sender=None, event=refund_event("re_usd_1", PI, 5000)
        )

        order.refresh_from_db()
        assert not order.payment_transactions.exists()
        assert AMOUNT_MISMATCH_FLAG in order.metadata
        assert any("re_usd_1" in note for note in _notes(order))

    def test_a_failed_refund_of_it_is_noted_not_booked(self):
        order = _flagged_order()

        handle_stripe_refund_failed(
            sender=None,
            event=refund_event(
                "re_usd_2",
                PI,
                5000,
                status="failed",
                event_type="refund.failed",
            ),
        )

        order.refresh_from_db()
        assert not order.payment_transactions.exists()
        assert any("re_usd_2" in note for note in _notes(order))

    def test_a_lost_dispute_on_it_is_noted_not_booked(self):
        order = _flagged_order()

        with patch(
            "order.webhooks.stripe.disputes.send_dispute_notification_email.apply_async"
        ) as email:
            handle_stripe_dispute_closed(sender=None, event=_dispute_event())

        order.refresh_from_db()
        assert not order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGEBACK
        ).exists()
        assert AMOUNT_MISMATCH_FLAG in order.metadata
        assert any("dp_usd_1" in note for note in _notes(order))
        email.assert_not_called()

    def test_a_refund_of_a_payment_the_ledger_has_not_seen_still_raises(self):
        """Only a payment the flag names is left alone: any other payment
        without a row may still be on its way, so Stripe must redeliver."""
        OrderFactory(num_order_items=0, payment_id="pi_late", metadata={})

        with pytest.raises(ValueError, match="does not hold"):
            handle_stripe_refund_made(
                sender=None, event=refund_event("re_late", "pi_late", 5000)
            )

    def test_viva_finds_no_charge_and_asks_viva_nothing(self):
        order = _flagged_order()
        order.metadata["unbooked_payment_ids"] = ["viva-txn-1"]
        order.save(update_fields=["metadata"])

        with patch(
            "order.payments.ledger_entries.LedgerEntries.ensure_charge"
        ) as ensure:
            charge = _viva_charge_for(order, "viva-txn-1", "viva-event-1")

        assert charge is None
        ensure.assert_not_called()
        assert any("viva-event-1" in note for note in _notes(order))


def test_a_reversal_of_an_unbooked_payment_reads_nothing_from_viva_for_it():

    parent = "e32827bb-03bf-43d1-abe9-593eb5d2cd43"
    order = _flagged_order()
    order.metadata["unbooked_payment_ids"] = [parent]
    order.save(update_fields=["metadata"])
    read = {"reported": object()}

    with (
        patch.object(
            verification, "_read_event_transaction", return_value=read
        ),
        patch.object(
            verification, "_verify_viva_reversal", return_value=True
        ) as verify,
        patch(
            "order.payments.viva_provider.VivaWalletPaymentProvider.get_payment_status"
        ) as status,
    ):
        answer = verification._read_reversal(
            order, {"ParentId": parent}, "refund-1"
        )

    assert answer is read
    assert "parent" not in answer
    status.assert_not_called()
    verify.assert_not_called()


class TestStaffRefundingIt:
    def test_refund_order_refuses_cleanly(self):

        order = _flagged_order()
        # Staff marked the money received by hand, as for any order whose
        # payment the store has confirmed; the capture is still the provider's.
        type(order).objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.COMPLETED,
            pay_way=PayWayFactory.create_online_payment("stripe"),
        )
        order.refresh_from_db()
        provider = Mock()
        provider.get_payment_status.return_value = (
            PaymentStatus.COMPLETED,
            {"amount": 10, "currency": "USD"},
        )

        with (
            patch(
                "order.payments.payment.get_payment_provider",
                return_value=provider,
            ),
            patch(
                "order.payments.payment.get_payment_provider_class"
            ) as provider_class,
            patch(
                "order.payments.payment.registered_provider_codes",
                return_value={"stripe"},
            ),
            pytest.raises(PaymentError) as caught,
        ):
            provider_class.return_value.captured.return_value = True
            RefundService.refund_order(order, reason="test")

        assert "dashboard" in str(caught.value)
        assert not order.payment_transactions.exists()


class TestOneNotePerEventAndEveryUnbookedPayment:
    def test_one_dashboard_refund_leaves_one_note(self):
        order = _flagged_order()

        handle_stripe_refund_made(
            sender=None, event=refund_event("re_one", PI, 5000)
        )
        handle_stripe_refund_made(
            sender=None,
            event=refund_event("re_one", PI, 5000, event_type="refund.updated"),
        )
        handle_stripe_refund_failed(
            sender=None,
            event=refund_event(
                "re_one",
                PI,
                5000,
                status="failed",
                event_type="refund.failed",
            ),
        )

        order.refresh_from_db()
        assert sum("re_one" in note for note in _notes(order)) == 1

    def test_two_events_for_two_refunds_leave_two_notes(self):
        order = _flagged_order()

        handle_stripe_refund_made(
            sender=None, event=refund_event("re_a", PI, 1000)
        )
        handle_stripe_refund_made(
            sender=None, event=refund_event("re_b", PI, 1000)
        )

        order.refresh_from_db()
        assert sum("re_a" in note for note in _notes(order)) == 1
        assert sum("re_b" in note for note in _notes(order)) == 1

    def test_a_refund_whose_id_is_inside_an_earlier_ones_is_still_noted(self):
        """The earlier note is matched on the event's id, not on its text."""
        order = _flagged_order()

        handle_stripe_refund_made(
            sender=None, event=refund_event("re_12", PI, 5000)
        )
        handle_stripe_refund_made(
            sender=None, event=refund_event("re_1", PI, 5000)
        )

        order.refresh_from_db()
        assert sum("(re_12)" in note for note in _notes(order)) == 1
        assert sum("(re_1)" in note for note in _notes(order)) == 1

    def test_an_unrelated_note_naming_the_id_does_not_hide_the_event(self):
        order = _flagged_order()
        OrderHistory.log_note(order=order, note="Customer wrote about re_one")

        handle_stripe_refund_made(
            sender=None, event=refund_event("re_one", PI, 5000)
        )

        assert sum("(re_one)" in note for note in _notes(order)) == 1

    def test_a_first_payment_met_again_after_a_second_alerts_no_one_again(
        self,
    ):
        order = _flagged_order()
        owed = order.calculate_order_total_amount()
        metadata = binding_metadata(PaymentPurpose.ORDER, order.uuid)

        with patch("emails.send.send_email") as send:
            PaymentSettlementService.handle_payment_succeeded(
                "pi_usd_2",
                captured=Money(owed.amount, "USD"),
                metadata=metadata,
            )
            assert send.call_count == 1
            PaymentSettlementService.handle_payment_succeeded(
                PI,
                captured=Money(owed.amount, "USD"),
                metadata=metadata,
            )
            assert send.call_count == 1

        order.refresh_from_db()
        assert order.metadata["payment_mismatch_alerted_ids"] == [
            PI,
            "pi_usd_2",
        ]
        assert order.metadata["unbooked_payment_ids"] == [PI, "pi_usd_2"]

    def test_a_redelivery_after_staff_decided_the_order_alerts_no_one(self):
        order = _flagged_order()
        owed = order.calculate_order_total_amount()
        # Staff accepted the money by hand: the order no longer awaits review.
        type(order).objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.COMPLETED
        )

        with patch("emails.send.send_email") as send:
            PaymentSettlementService.handle_payment_succeeded(
                PI, captured=Money(owed.amount, "USD")
            )

        send.assert_not_called()
        order.refresh_from_db()
        assert order.metadata["payment_mismatch_alerted_ids"] == [PI]
        assert sum(PI in note for note in _notes(order)) == 1

    def test_a_second_unbooked_payment_does_not_hide_the_first(self):
        order = _flagged_order()
        owed = order.calculate_order_total_amount()
        # A second foreign payment of the same order replaces the flag.
        with patch("emails.send.send_email"):
            PaymentSettlementService.handle_payment_succeeded(
                "pi_usd_2",
                captured=Money(owed.amount, "USD"),
                metadata=binding_metadata(PaymentPurpose.ORDER, order.uuid),
            )
        order.refresh_from_db()
        assert order.metadata[AMOUNT_MISMATCH_FLAG]["transaction_id"] == (
            "pi_usd_2"
        )
        assert order.metadata["unbooked_payment_ids"] == [PI, "pi_usd_2"]

        # A refund of the FIRST must neither raise nor book.
        handle_stripe_refund_made(
            sender=None, event=refund_event("re_first", PI, 5000)
        )
        with patch(
            "order.webhooks.stripe.disputes.send_dispute_notification_email.apply_async"
        ):
            handle_stripe_dispute_closed(sender=None, event=_dispute_event())

        order.refresh_from_db()
        assert not order.payment_transactions.exists()
        assert any("re_first" in note for note in _notes(order))
        assert any("dp_usd_1" in note for note in _notes(order))
