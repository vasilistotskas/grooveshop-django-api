"""The myDATA credit documents (11.4): one for every refund of a registered
receipt, and for value returned onto gift cards and points. AADE is the
only seam faked (see ``test_mydata_lifecycle``).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.accounting.credit_allocation import pieces as credit_pieces
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation import room as credit_room
from order.accounting.credit_documents import (
    CreditExceedsReceiptError,
    create_pending_credits,
    credit_breakdown,
)
from order.accounting.invoicing import (
    generate_invoice,
)
from order.admin.order import OrderAdmin
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import PaymentTransactionFactory
from order.lifecycle.service import OrderLifecycleService
from order.models import Invoice, Order, RetailCredit
from order.models.invoice import MyDataStatus
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.models.retail_credit import CreditReason
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import OfflineSettlementService
from order.refunds.service import RefundService
from order.tasks.credit_receipts import issue_credits_for_staff
from order.tasks.mydata import (
    send_invoice_to_mydata,
)
from order.webhooks.stripe.refunds import handle_stripe_refund_made
from order.webhooks.viva.reversals import _handle_reversal_created
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    PI,
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.store_settings import set_store_setting_int
from tests.utils.stripe_refunds import FakeStripeRefunds, refund_event
from tests.utils.viva import (
    REVERSAL_CREATED_EVENT,
    FakeVivaApi,
    retrieve_refund,
    retrieve_transaction,
)
from user.factories import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("receipt_render_and_site"),
]


class TestCreditForEveryRefundSource:
    def _shipped(self, **kwargs):
        order = paid_receipt_order(lines=(("24", "100.00"),), **kwargs)
        registered_receipt_of(order)
        return order

    def _assert_one_credit(self, order, aade, amount: str):
        [credit] = credits_of(order)
        [sent] = aade.credits
        assert sent.invoice_type == "11.4"
        # AADE forbids correlatedInvoices on an 11.4 (error 205): the link to
        # the receipt is ours only.
        assert sent.correlated is None
        assert credit.invoice == Invoice.objects.get(order=order)
        assert sent.gross == Decimal(amount)
        assert sent.net + sent.vat == sent.gross
        assert credit.total == eur(amount)
        assert credit.mydata_status == MyDataStatus.CONFIRMED
        assert credit.mydata_mark == aade.marks[-1]
        assert credit.reason == CreditReason.REFUND
        assert credit.refund is not None

    def test_the_in_app_refund(self):
        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            order = self._shipped()
            RefundService.refund_order(order, reason="return")

        self._assert_one_credit(order, aade, "100.00")

    def test_the_staff_refund_action(self):
        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        admin = OrderAdmin(Order, AdminSite())
        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            order = self._shipped()
            # The action is offered where a return is handled.
            Order.objects.filter(pk=order.pk).update(
                status=OrderStatus.DELIVERED
            )
            request = RequestFactory().post(
                "/admin/order/order/",
                {
                    "_form_submitted": "true",
                    "amount": "30.00",
                    "reason": "RETURNED",
                    "note": "One item came back",
                },
            )
            request.user = staff
            request.session = {}

            request._messages = FallbackStorage(request)
            admin.refund_payment(request, object_id=order.pk)

        self._assert_one_credit(order, aade, "30.00")

    def test_a_stripe_dashboard_refund_webhook(self, refund_states):
        event = refund_event("re_dashboard", PI, 4000)
        with mydata_enabled(), FakeAade() as aade:
            order = self._shipped()
            handle_stripe_refund_made(sender=None, event=event)
            # Stripe redelivers the event: nothing new on the ledger, so no
            # second document.
            handle_stripe_refund_made(sender=None, event=event)

        self._assert_one_credit(order, aade, "40.00")

    def test_a_viva_reversal_webhook(self):
        refund_id = REVERSAL_CREATED_EVENT["EventData"]["TransactionId"]
        payment_id = REVERSAL_CREATED_EVENT["EventData"]["ParentId"]
        order_code = REVERSAL_CREATED_EVENT["EventData"]["OrderCode"]
        viva = FakeVivaApi(
            transactions={
                payment_id: (
                    200,
                    retrieve_transaction(
                        amount=100.0, orderCode=order_code, statusId="R"
                    ),
                ),
                refund_id: (
                    200,
                    retrieve_refund(amount=25.0, order_code=order_code),
                ),
            }
        )
        with mydata_enabled(), FakeAade() as aade, viva:
            order = paid_receipt_order(
                lines=(("24", "100.00"),),
                pay_way=PayWayFactory.create_online_payment("viva_wallet"),
                payment_id=payment_id,
                payment_method="viva_wallet",
                metadata={"viva_order_codes": [str(order_code)]},
            )
            # The capture is Viva's, not the helper's Stripe row.
            order.payment_transactions.all().delete()
            PaymentTransactionFactory(
                order=order,
                provider="viva_wallet",
                provider_reference=payment_id,
                amount=eur("100.00"),
            )
            registered_receipt_of(order)
            data = REVERSAL_CREATED_EVENT["EventData"]
            _handle_reversal_created(order, data, refund_id)
            _handle_reversal_created(order, data, refund_id)

        self._assert_one_credit(order, aade, "25.00")


class TestPartialCredits:
    def test_partial_credits_split_over_the_rates_and_sum_to_the_receipt(self):
        order = paid_receipt_order(
            lines=(("24", "60.00"), ("13", "40.00")),
            shipping="5.00",
        )
        refunds = ["30.00", "20.01", "54.99"]

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            invoice = registered_receipt_of(order)
            for amount in refunds[:2]:
                RefundService.refund_order(order, amount=eur(amount))
            # Two partial credits, together below the receipt.
            assert sum(c.gross for c in aade.credits) == Decimal("50.01")
            assert sum(c.gross for c in aade.credits) < invoice.total.amount
            RefundService.refund_order(order, amount=eur(refunds[2]))

        assert [c.gross for c in aade.credits] == [Decimal(a) for a in refunds]
        for credit in aade.credits:
            assert credit.net + credit.vat == credit.gross
            # A mixed order credits both rates, never one of them.
            assert {line.category for line in credit.lines} == {"1", "2"}
        # Never more than the receipt's net at any point (our cap is the only
        # guard: AADE cannot link an 11.4 to its receipt)
        # and exactly the receipt's net and VAT once everything is back.
        running = Decimal(0)
        for credit in aade.credits:
            running += credit.net
            assert running <= invoice.subtotal.amount
        assert sum(c.net for c in aade.credits) == invoice.subtotal.amount
        assert sum(c.vat for c in aade.credits) == invoice.total_vat.amount
        assert [c.reason for c in credits_of(order)] == [
            CreditReason.REFUND
        ] * 3

    def test_a_credit_past_the_receipt_is_never_sent(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade():
            invoice = registered_receipt_of(order)
            # The ledger says 150 came back, more than the receipt holds.
            charge = order.payment_transactions.get()
            row = PaymentTransactionFactory(
                order=order,
                kind=PaymentTransactionKind.REFUND,
                charge=charge,
                amount=eur("150.00"),
                provider_reference="re_too_much",
            )
            row.__class__.objects.filter(pk=row.pk).update(
                created_at=invoice.created_at
            )
            create_pending_credits(order.id)

        # Cut to what the receipt holds when the refund was decided, and
        # said so once: never the 150.00 the ledger claims.
        [credit] = RetailCredit.objects.all()
        assert credit.total.amount == Decimal("100.00")
        assert (
            order.history.filter(
                new_value__note__icontains="receipt holds"
            ).count()
            == 1
        )

    def test_cumulative_net_never_passes_the_receipt_with_awkward_cents(self):
        """Credits of 3.33, 3.33, 3.33 and 0.01 against 10.00 at 24%
        (receipt net 8.06): rounding each credit's net on its own would
        credit 8.08, past the receipt, and nothing at AADE would catch it. The net is derived from the
        cumulative gross, so it ends exactly on 8.06."""
        receipt = [
            {
                "rate": "24.00",
                "subtotal": "8.06",
                "vat": "1.94",
                "gross": "10.00",
            }
        ]
        prior: list[list[dict[str, str]]] = []
        nets = []
        for amount in ("3.33", "3.33", "3.33", "0.01"):
            rows = credit_breakdown(receipt, prior, Decimal(amount))
            prior.append(rows)
            nets.append(sum(Decimal(r["subtotal"]) for r in rows))
            assert sum(nets) <= Decimal("8.06")
        assert sum(nets) == Decimal("8.06")
        assert sum(
            Decimal(r["vat"]) for rows in prior for r in rows
        ) == Decimal("1.94")

    def test_credit_breakdown_refuses_more_than_the_receipt_holds(self):
        receipt = [
            {
                "rate": "24.00",
                "subtotal": "8.06",
                "vat": "1.94",
                "gross": "10.00",
            }
        ]
        first = credit_breakdown(receipt, [], Decimal("9.00"))
        with pytest.raises(CreditExceedsReceiptError):
            credit_breakdown(receipt, [first], Decimal("1.01"))


class TestNoCreditWithoutAReceipt:
    def test_a_refund_before_the_receipt_needs_no_document(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            RefundService.refund_order(order, amount=eur("10.00"))
            registered_receipt_of(order)
            create_pending_credits(order.id)

        assert len(aade.receipts) == 1
        assert aade.credits == []
        assert not RetailCredit.objects.exists()

    def test_a_refund_waits_for_the_receipt_to_be_registered(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            mark_shipped(order)
            # The receipt row exists; AADE has not registered it yet.
            generate_invoice(order)
            RefundService.refund_order(order, amount=eur("40.00"))
            assert aade.sent == []
            assert not RetailCredit.objects.exists()

            # Registered: the refund that waited gets its document.
            send_invoice_to_mydata(order.id)

        [receipt] = aade.receipts
        [credit] = aade.credits
        assert credit.correlated is None
        assert credit.gross == Decimal("40.00")
        assert receipt.gross == Decimal("100.00")

    def test_issuing_credits_twice_creates_one(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("40.00"))
            assert create_pending_credits(order.id) == []
            assert create_pending_credits(order.id) == []

        assert len(aade.credits) == 1
        assert credits_of(order).count() == 1


class TestOrderClosedWithoutASale:
    def test_a_returned_cash_on_delivery_parcel_is_credited_in_full(self):
        order = paid_receipt_order(
            lines=(("24", "50.00"), ("13", "30.00")),
            shipping="5.00",
            paid_online=False,
        )
        with mydata_enabled(), FakeAade() as aade:
            invoice = registered_receipt_of(order)
            # The courier brings the refused parcel back: the unpaid payment
            # settles to CANCELED and the sale never happened.
            OrderLifecycleService.update_order_status(
                order, OrderStatus.RETURNED
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.CANCELED
        [sent] = aade.credits
        assert sent.gross == invoice.total.amount == Decimal("85.00")
        assert sent.net == invoice.subtotal.amount
        assert sent.correlated is None
        assert credits_of(order).get().invoice == invoice
        [credit] = credits_of(order)
        assert credit.reason == CreditReason.SETTLEMENT
        assert credit.refund is None
        # Idempotent: the order closing again, or staff pressing the
        # button, issues nothing more.
        with mydata_enabled(), FakeAade() as again:
            create_pending_credits(order.id)
        assert again.sent == []

    def test_a_fully_refunded_order_also_credits_the_gift_card_share(self):
        """The receipt covers the whole sale; the provider only refunds the
        card's share. The rest (returned to the gift card) is credited by
        the settlement, so the credits add up to the receipt."""
        order = paid_receipt_order(lines=(("24", "105.00"),), paid_online=True)
        set_store_setting_int("MYDATA_GIFT_CARD_PAYMENT_TYPE", 5)
        # 5.00 of the 105.00 was paid with a gift card: the capture is 100.
        Order.objects.filter(pk=order.pk).update(gift_card_amount=eur("5.00"))
        charge = order.payment_transactions.get()
        charge.__class__.objects.filter(pk=charge.pk).update(
            amount=eur("100.00")
        )
        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            invoice = registered_receipt_of(order)
            RefundService.refund_order(order, reason="return")

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        assert sorted(c.gross for c in aade.credits) == [
            Decimal("5.00"),
            Decimal("100.00"),
        ]
        [receipt] = aade.receipts
        assert receipt.payments == [
            (5, Decimal("5.00")),
            (7, Decimal("100.00")),
        ]
        assert sorted(c.payments for c in aade.credits) == [
            [(5, Decimal("5.00"))],
            [(7, Decimal("100.00"))],
        ]
        assert sum(c.gross for c in aade.credits) == invoice.total.amount
        assert sum(c.net for c in aade.credits) == invoice.subtotal.amount
        assert {c.reason for c in credits_of(order)} == {
            CreditReason.REFUND,
            CreditReason.SETTLEMENT,
        }

    def test_a_returned_paid_order_refunded_in_full_is_credited_in_full(self):
        """After shipment an order is not cancelled but returned, and the
        refund that follows credits the whole receipt."""
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            invoice = registered_receipt_of(order)
            OrderLifecycleService.update_order_status(
                order, OrderStatus.RETURNED
            )
            RefundService.refund_order(order, reason="returned")

        assert sum(c.gross for c in aade.credits) == invoice.total.amount
        assert all(c.correlated is None for c in aade.credits)
        assert {c.invoice for c in credits_of(order)} == {invoice}


class TestHowTheDocumentsSayItWasPaid:
    REFUSED = (
        "Failed to build myDATA payload: Nothing on this order says how it "
        "was paid. Choose its payment method on the order's page, then send "
        "the document to myDATA again."
    )

    @pytest.fixture(autouse=True)
    def _a_store_in_english(self, settings):
        settings.LANGUAGE_CODE = "en"

    @staticmethod
    def _old_order_without_its_pay_way(order):
        """Migration 0124 gave every order ``online``, and 0125 corrected only
        those that still had their pay way."""
        Order.objects.filter(pk=order.pk).update(
            pay_way=None, placed_settlement=PaySettlement.ONLINE
        )

    def _assert_refused(self, document):
        assert document.mydata_status == MyDataStatus.REJECTED
        assert document.mydata_error_code == "BUILD"
        assert document.mydata_error_message == self.REFUSED

    def test_a_refund_of_the_couriers_cash_beside_a_late_charge(self):
        with mydata_enabled(), FakeAade() as aade:
            order = paid_receipt_order(
                lines=(("24", "124.00"),), paid_online=False
            )
            registered_receipt_of(order)
            OfflineSettlementService.settle_cod_payment(
                order,
                amount=eur("124.00"),
                provider="acs_cod",
                reference="9900000001",
            )
            LedgerEntries.record_charge(
                order, amount=eur("10.00"), provider="stripe", reference=PI
            )
            RefundService.refund_order(
                Order.objects.get(pk=order.pk),
                amount=eur("50.00"),
                repayment_reference="TRX-1",
            )

        assert [r.payments for r in aade.receipts] == [[(3, Decimal(124))]]
        # The first 10 gave back what was paid twice, which owes no credit.
        assert [c.payments for c in aade.credits] == [[(3, Decimal(40))]]

    def test_a_receipt_nothing_says_how_it_was_paid(self):
        order = paid_receipt_order(paid_online=False)
        pay_way = order.pay_way
        self._old_order_without_its_pay_way(order)
        order.refresh_from_db()
        mark_shipped(order)
        with mydata_enabled(), FakeAade() as aade:
            generate_invoice(order)
            assert send_invoice_to_mydata(order.pk) is False
            self._assert_refused(Invoice.objects.get(order=order))
            assert aade.sent == []

            Order.objects.filter(pk=order.pk).update(pay_way=pay_way)
            assert send_invoice_to_mydata(order.pk) is True

        assert [r.payments for r in aade.receipts] == [[(3, Decimal(100))]]

    def test_a_credit_nothing_says_how_it_was_paid(self):
        with mydata_enabled(), FakeAade() as aade:
            order = paid_receipt_order(paid_online=False)
            pay_way = order.pay_way
            registered_receipt_of(order)
            self._old_order_without_its_pay_way(order)
            order.refresh_from_db()
            OrderLifecycleService.update_order_status(
                order, OrderStatus.RETURNED
            )
            [credit] = credits_of(order)
            self._assert_refused(credit)
            assert aade.credits == []

            Order.objects.filter(pk=order.pk).update(pay_way=pay_way)
            assert (
                issue_credits_for_staff(order, receipt_id=credit.invoice_id)
                is None
            )

        assert [c.payments for c in aade.credits] == [[(3, Decimal(100))]]


class TestCreditForValueReturnedOntoGiftCardsAndPoints:
    """Value that goes back onto gift cards or points AFTER the receipt
    exists reverses the sale as a provider refund does: one retail credit
    (11.4) for it, through the same path. Before the receipt it was netted
    (no credit); a chargeback never has one."""

    @pytest.fixture(autouse=True)
    def _stripe(self):
        with FakeStripeRefunds():
            yield

    def _gift_card_order(self, *, card="60.00", gift="40.00"):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        Order.objects.filter(pk=order.pk).update(
            gift_card_amount=eur(gift), amount_due=eur(card)
        )
        order.refresh_from_db()
        charge = order.payment_transactions.get()
        if Decimal(card) > 0:
            charge.amount = eur(card)
            charge.save(update_fields=["amount"])
        else:
            # Paid entirely with the gift card: no provider payment.
            charge.delete()
            Order.objects.filter(pk=order.pk).update(
                pay_way=None, payment_id=""
            )
            order.refresh_from_db()
        GiftCardTransaction.objects.create(
            gift_card=GiftCardFactory(initial_value=eur(gift)),
            kind=GiftCardTransactionKind.REDEEM,
            amount=-Decimal(gift),
            order=order,
        )
        return order

    def test_a_gift_card_return_after_the_receipt_makes_one_credit(self):
        order = self._gift_card_order(card="0.00", gift="100.00")
        with mydata_enabled(), FakeAade() as aade:
            registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("40.00"))

        [credit] = credits_of(order)
        assert credit.total == eur("40.00")
        assert credit.refund is None
        assert credit.refund_attempt is not None
        assert [c.gross for c in aade.credits] == [Decimal("40.00")]

    def test_a_mixed_refund_credits_the_whole_returned_value(self):
        order = self._gift_card_order()
        with mydata_enabled(), FakeAade() as aade:
            registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("75.00"))

        issued = list(credits_of(order))
        assert sum((c.total.amount for c in issued), Decimal(0)) == Decimal(
            "75.00"
        )
        assert sorted(c.total.amount for c in issued) == [
            Decimal("15.00"),
            Decimal("60.00"),
        ]
        assert sum((c.gross for c in aade.credits), Decimal(0)) == Decimal(
            "75.00"
        )
        for credit in issued:
            assert credit.mydata_status == MyDataStatus.CONFIRMED

    def test_a_return_before_the_receipt_makes_no_credit(self):
        order = self._gift_card_order()
        RefundService.refund_order(order, amount=eur("75.00"))

        with mydata_enabled(), FakeAade() as aade:
            invoice = registered_receipt_of(order)
            create_pending_credits(order.id)

        assert invoice.total == eur("25.00")
        assert not credits_of(order).exists()
        assert aade.credits == []

    def test_the_credits_never_exceed_the_receipt(self):
        order = self._gift_card_order()
        with mydata_enabled(), FakeAade() as aade:
            invoice = registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("60.00"))
            RefundService.refund_order(order)
            create_pending_credits(order.id)

        total = sum((c.total.amount for c in credits_of(order)), Decimal(0))
        assert total == invoice.total.amount == Decimal("100.00")
        assert sum((c.gross for c in aade.credits), Decimal(0)) == total

    def test_a_repeat_makes_no_second_credit(self):
        order = self._gift_card_order(card="0.00", gift="100.00")
        with mydata_enabled(), FakeAade() as aade:
            registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("40.00"))
            create_pending_credits(order.id)
            create_pending_credits(order.id)

        assert credits_of(order).count() == 1
        assert len(aade.credits) == 1

    def test_a_return_made_before_the_cut_off_is_not_credited(self):
        """Value returned before the receipt row existed was netted; its
        attempt must not be credited by a later reconciliation."""
        order = self._gift_card_order()
        RefundService.refund_order(order, amount=eur("75.00"))
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            create_pending_credits(order.id)

        assert not credits_of(order).exists()

    def test_the_credit_is_for_what_went_back_not_what_was_claimed(self):

        order = self._gift_card_order(card="0.00", gift="100.00")
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            attempt = RefundAttempt.objects.create(
                order=order,
                kind=RefundAttemptKind.STORED_VALUE,
                charge=None,
                amount=eur("50.00"),
                status=RefundAttemptStatus.SETTLED,
            )
            # The claim fixed its share of the receipt's rates.

            credit_records.store(
                order,
                credit_pieces.pieces_of(
                    credit_room.allocate_pro_rata(order, Decimal(50))
                ),
                refund_attempt=attempt,
            )
            redeem = GiftCardTransaction.objects.get(
                order=order, kind=GiftCardTransactionKind.REDEEM
            )
            # A race returned most of the claim elsewhere: only 20 went back
            # under this attempt.
            GiftCardTransaction.objects.create(
                gift_card=redeem.gift_card,
                kind=GiftCardTransactionKind.REFUND_CREDIT,
                amount=Decimal("20.00"),
                order=order,
                refund_attempt=attempt,
            )
            create_pending_credits(order.id)

        [credit] = credits_of(order)
        assert credit.total == eur("20.00")
