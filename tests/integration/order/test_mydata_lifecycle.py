"""The myDATA retail document lifecycle: a receipt (11.1) when an order
ships, a credit document (11.4) for every refund of a registered receipt.

AADE's ``SendInvoices`` is the only seam that is faked
(``tests.utils.mydata.FakeAade``); everything between a status change or a
refund and the payload that would have gone to AADE is the real code path:
signals, tasks (eager), ledger, builder, persistence.

Legal anchors: ΕΛΠ (law 4308/2014) art. 12(4) (a credit document for every
refund) and art. 13(a) (the receipt is issued at delivery or the start of
the shipment). Invoices (1.1) are not issued here at all: AADE decision
Α.1128/2025 art. 1(2).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.core import mail
from django.template.loader import render_to_string
from django.test import RequestFactory
from extra_settings.models import Setting

from country.factories import CountryFactory
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.accounting.credit_documents import (
    create_pending_credits,
)
from order.accounting.invoicing import (
    generate_invoice,
)
from order.accounting.receipt_render import (
    render_credit_pdf,
)
from order.accounting.receipt_rules import (
    ReceiptNotIssuable,
    refunded_before_receipt,
)
from order.admin.order import OrderAdmin
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import PaymentTransactionFactory
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.service import OrderLifecycleService
from order.models import Invoice, Order, RetailCredit
from order.models.invoice import MyDataStatus
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.tasks.mydata import (
    send_invoice_to_mydata,
)
from order.tasks.receipts import (
    generate_order_invoice,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("receipt_render_and_site"),
]


class TestReceiptIssuedWhenTheOrderShips:
    def test_shipping_issues_the_receipt_exactly_once(self):
        order = paid_receipt_order(lines=(("24", "124.00"),))

        with mydata_enabled(), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
            # Later moves, and a repeat, never issue a second receipt.
            OrderLifecycleService.update_order_status(
                order, OrderStatus.DELIVERED
            )
            OrderLifecycleService.update_order_status(
                order, OrderStatus.COMPLETED
            )
            generate_order_invoice(order.id)

        [receipt] = aade.receipts
        assert receipt.gross == Decimal("124.00")
        assert receipt.correlated is None
        invoice = Invoice.objects.get(order=order)
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert invoice.mydata_mark == aade.marks[0]
        assert aade.credits == []

    def test_the_customer_gets_the_receipt_not_an_invoice(self):
        order = paid_receipt_order(language_code="en")

        with mydata_enabled(), FakeAade():
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        [message] = [m for m in mail.outbox if "Receipt" in m.subject]
        assert message.subject == (
            f"Receipt {Invoice.objects.get(order=order).invoice_number} "
            f"for your order #{order.id}"
        )
        text = message.body.lower()
        assert "receipt" in text
        assert "invoice" not in text
        assert "τιμολ" not in text

    def test_the_greek_receipt_email_does_not_say_invoice_either(self):
        order = paid_receipt_order(language_code="el")

        with mydata_enabled(), FakeAade():
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        [message] = [
            m for m in mail.outbox if m.subject.startswith("Απόδειξη ")
        ]
        assert "τιμολόγι" not in message.body.lower()
        assert "τιμολόγι" not in message.subject.lower()
        assert "απόδειξη" in message.body.lower()

    def test_a_cash_on_delivery_order_is_issued_at_shipment_too(self):
        order = paid_receipt_order(
            lines=(("24", "50.00"), ("13", "30.00")),
            shipping="5.00",
            fee="2.00",
            paid_online=False,
        )

        with mydata_enabled(), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        [receipt] = aade.receipts
        assert receipt.gross == Decimal("87.00")
        # Cash, as the courier collects it; one row, the whole total.
        assert receipt.payments == [(3, Decimal("87.00"))]
        # Goods, shipping and the fee follow the rates of the goods: both
        # rates are on the document.
        assert {line.category for line in receipt.lines} == {"1", "2"}

    def test_nothing_is_issued_before_the_order_ships(self):
        order = paid_receipt_order()

        with mydata_enabled(), FakeAade() as aade:
            generate_order_invoice(order.id)  # even if someone asks

        assert aade.sent == []
        assert not Invoice.objects.filter(order=order).exists()

    def test_cancelling_before_shipment_leaves_no_document(self):
        order = paid_receipt_order()

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            OrderCancellation.cancel_order(
                order,
                "changed my mind",
                customer_initiated=False,
            )

        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        assert order.payment_status == PaymentStatus.REFUNDED
        # A refund was made, but there was never a receipt to credit.
        assert aade.sent == []
        assert not RetailCredit.objects.exists()
        assert not Invoice.objects.exists()

    def test_a_store_that_issues_by_hand_gets_nothing_automatic(self):
        order = paid_receipt_order()

        with mydata_enabled(auto_submit=False), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
            assert aade.sent == []
            # The staff action runs the same task.
            generate_order_invoice(order.id)

        assert len(aade.receipts) == 1

    def test_a_store_without_myDATA_issues_nothing(self):
        order = paid_receipt_order()

        with mydata_enabled(ready=False), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
            generate_order_invoice(order.id)

        assert aade.sent == []
        assert not Invoice.objects.filter(order=order).exists()

    def test_an_invoice_order_submits_nothing(self):
        """Staff issue the invoice in timologio: shipping or completing the
        order sends AADE nothing and creates no document."""
        order = paid_receipt_order(
            document_type=OrderDocumentTypeEnum.INVOICE,
            billing_vat_id="123456789",
            billing_company_name="Acme SA",
        )

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
            OrderLifecycleService.update_order_status(
                order, OrderStatus.DELIVERED
            )
            OrderLifecycleService.update_order_status(
                order, OrderStatus.COMPLETED
            )
            generate_order_invoice(order.id)
            RefundService.refund_order(order, amount=eur("10.00"))

        assert aade.sent == []
        assert not Invoice.objects.exists()
        assert not RetailCredit.objects.exists()


class TestDocuments:
    def test_the_credit_pdf_is_a_credit_receipt_not_an_invoice(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        captured: list[dict] = []

        def fake_render(context):
            captured.append(context)
            return b"%PDF-1.4 credit"

        with mydata_enabled(), FakeAade(), FakeStripeRefunds():
            registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("40.00"))
            credit = credits_of(order).get()
            with patch(
                "order.accounting.receipt_render.render_pdf_bytes",
                side_effect=fake_render,
            ):
                render_credit_pdf(credit)

        [context] = captured
        html = render_to_string("invoices/invoice.html", context)
        assert "RETAIL CREDIT RECEIPT" in html
        assert credit.credit_number in html
        assert str(credit.mydata_mark) in html
        assert "INVOICE" not in html
        assert credit.has_document()
        assert credit.document_file.name.startswith("invoices/")

    def test_the_sellers_country_code_prints_as_its_name(self):
        country = CountryFactory(alpha_2="GR")
        country.set_current_language("el")
        country.name = "Ελλάδα"
        country.save()
        order = paid_receipt_order(lines=(("24", "100.00"),))
        order.language_code = "el"
        order.save(update_fields=["language_code"])
        captured: list[dict] = []

        def fake_render(context):
            captured.append(context)
            return b"%PDF-1.4"

        with (
            mydata_enabled(),
            FakeAade(),
            FakeStripeRefunds(),
            patch(
                "order.accounting.receipt_render.render_pdf_bytes",
                side_effect=fake_render,
            ),
        ):
            Setting.objects.update_or_create(
                name="INVOICE_SELLER_COUNTRY",
                defaults={"value_type": "string", "value_string": "GR"},
            )
            invoice = registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("40.00"))
            render_credit_pdf(credits_of(order).get())

        assert captured
        assert {c["is_credit"] for c in captured} == {False, True}
        assert {c["seller"]["country"] for c in captured} == {"Ελλάδα"}
        invoice.refresh_from_db()
        assert invoice.seller_snapshot["country"] == "GR"

    def test_the_receipt_pdf_is_a_receipt_not_an_invoice(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        captured: list[dict] = []

        def fake_render(context):
            captured.append(context)
            return b"%PDF-1.4 receipt"

        mark_shipped(order)
        with (
            mydata_enabled(auto_submit=False),
            patch(
                "order.accounting.receipt_render.render_pdf_bytes",
                side_effect=fake_render,
            ),
        ):
            generate_invoice(order)

        html = render_to_string("invoices/invoice.html", captured[0])
        assert "RETAIL RECEIPT" in html
        assert "INVOICE" not in html
        assert "Bill to" not in html


class TestInvoiceOrdersInTheAdmin:
    def _admin(self):
        return OrderAdmin(Order, AdminSite())

    def test_staff_see_what_they_need_to_issue_the_invoice(self):
        order = paid_receipt_order(
            lines=(("24", "62.00"), ("13", "11.30")),
            shipping="5.00",
            document_type=OrderDocumentTypeEnum.INVOICE,
            billing_vat_id="123456789",
            billing_company_name="Acme SA",
            billing_tax_office="Athens A",
            billing_activity="Retail",
            billing_street="Main",
            billing_street_number="5",
            billing_city="Athens",
            billing_zipcode="10431",
            billing_country="GR",
        )

        summary = str(self._admin().timologio_summary(order))

        for needle in (
            "Acme SA",
            "123456789",
            "Athens A",
            "Retail",
            "Main 5",
            "10431 Athens",
            "24",
            "13",
            "78.30",
        ):
            assert needle in summary

    def test_a_receipt_order_has_nothing_to_issue_by_hand(self):
        order = paid_receipt_order()
        assert self._admin().timologio_summary(order) == "—"

    def test_the_timologio_marks_are_recorded_on_the_order(self):
        order = paid_receipt_order(document_type=OrderDocumentTypeEnum.INVOICE)
        admin = self._admin()
        request = RequestFactory().get("/")
        request.user = UserAccountFactory(is_staff=True, is_superuser=True)
        fields = admin.get_fields(request, order)
        for name in (
            "timologio_invoice_number",
            "timologio_invoice_mark",
            "timologio_credit_number",
            "timologio_credit_mark",
        ):
            assert name in fields
            assert name not in admin.get_readonly_fields(request, order)

        Order.objects.filter(pk=order.pk).update(
            timologio_invoice_number="Α-123",
            timologio_invoice_mark=400001234567890,
            timologio_credit_number="Π-7",
            timologio_credit_mark=400001234567999,
        )
        order.refresh_from_db()
        assert order.timologio_invoice_mark == 400001234567890
        assert order.timologio_credit_mark == 400001234567999
        card = admin._document_card(order, None, platform_issues=False)
        assert card["value"] == "Α-123"
        assert "timologio" in str(card["footer"])

    def test_a_receipt_orders_card_shows_the_registered_receipt(self):
        order = paid_receipt_order()
        with mydata_enabled(), FakeAade():
            invoice = registered_receipt_of(order)
        card = self._admin()._document_card(
            order, invoice, platform_issues=True
        )
        assert card["value"] == invoice.invoice_number


class TestReceiptNetOfRefundsMadeBeforeIt:
    """A retail receipt documents the sale for the consideration actually
    paid. Money returned BEFORE it is issued reduces it, and no credit
    document follows for that money; a credit (11.4) only corrects a
    receipt that exists. Money returned after it gets a credit as ever."""

    @pytest.fixture(autouse=True)
    def _stripe(self):
        # One Stripe for the test, so each refund gets its own id.
        with FakeStripeRefunds():
            yield

    def _refund(self, order, amount=None):
        RefundService.refund_order(
            order, amount=eur(amount) if amount else None
        )

    def test_the_receipt_is_for_the_total_less_the_refund(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        self._refund(order, "30.00")

        with mydata_enabled(), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        [receipt] = aade.receipts
        assert receipt.gross == Decimal("70.00")
        invoice = Invoice.objects.get(order=order)
        assert invoice.total == eur("70.00")
        # The full 100.00 is 80.65 + 19.35; the 30.00 returned is 24.19 +
        # 5.81 (the credit rule), so what is left is 56.46 + 13.54.
        [row] = invoice.vat_breakdown
        assert Decimal(row["rate"]) == 24
        assert (row["subtotal"], row["vat"], row["gross"]) == (
            "56.46",
            "13.54",
            "70.00",
        )
        assert aade.credits == []
        assert not credits_of(order).exists()

    def test_it_is_split_over_the_rates_as_a_credit_would_be(self):
        order = paid_receipt_order(lines=(("24", "124.00"), ("13", "113.00")))
        self._refund(order, "59.25")

        with mydata_enabled(), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        invoice = Invoice.objects.get(order=order)
        rows = {Decimal(r["rate"]): r for r in invoice.vat_breakdown}
        # 59.25 of 237.00: proportional to what each rate holds (25%).
        assert Decimal(rows[Decimal(24)]["gross"]) == Decimal("93.00")
        assert Decimal(rows[Decimal(13)]["gross"]) == Decimal("84.75")
        assert invoice.total == eur("177.75")
        [receipt] = aade.receipts
        assert receipt.gross == Decimal("177.75")
        for row in invoice.vat_breakdown:
            assert Decimal(row["subtotal"]) + Decimal(row["vat"]) == Decimal(
                row["gross"]
            )

    def test_a_refund_after_the_receipt_gets_a_credit(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        self._refund(order, "30.00")

        with mydata_enabled(), FakeAade() as aade:
            invoice = registered_receipt_of(order)
            assert invoice.total == eur("70.00")
            self._refund(order, "20.00")

        [credit] = credits_of(order)
        assert credit.total == eur("20.00")
        assert [c.gross for c in aade.credits] == [Decimal("20.00")]

    def test_a_refund_before_never_produces_a_credit(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        self._refund(order, "30.00")
        self._refund(order, "10.00")

        with mydata_enabled(), FakeAade() as aade:
            registered_receipt_of(order)
            create_pending_credits(order.id)

        assert not credits_of(order).exists()
        assert aade.credits == []

    def test_the_value_returned_onto_a_gift_card_counts_too(self):

        order = paid_receipt_order(lines=(("24", "100.00"),), paid_online=True)
        Order.objects.filter(pk=order.pk).update(
            gift_card_amount=eur("40.00"), amount_due=eur("60.00")
        )
        order.refresh_from_db()
        PaymentTransaction = order.payment_transactions.get()
        PaymentTransaction.amount = eur("60.00")
        PaymentTransaction.save(update_fields=["amount"])
        card = GiftCardFactory(initial_value=eur("40.00"))
        GiftCardTransaction.objects.create(
            gift_card=card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=Decimal("-40.00"),
            order=order,
        )
        # 60 card + 40 gift card; a EUR 100 return gives both back.
        self._refund(order, "70.00")

        assert refunded_before_receipt(order) == Decimal("70.00")
        with mydata_enabled(), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
        [receipt] = aade.receipts
        assert receipt.gross == Decimal("30.00")

    def test_a_chargeback_before_the_receipt_does_not_reduce_it(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get()
        PaymentTransactionFactory(
            order=order,
            charge=charge,
            kind=PaymentTransactionKind.CHARGEBACK,
            amount=eur("30.00"),
            provider_reference="dp_before",
        )

        with mydata_enabled(), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        [receipt] = aade.receipts
        assert receipt.gross == Decimal("100.00")
        assert aade.credits == []

    def test_a_refund_that_failed_does_not_reduce_it(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get()
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )
        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )

        with mydata_enabled(), FakeAade() as aade:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        [receipt] = aade.receipts
        assert receipt.gross == Decimal("100.00")

    def test_everything_refunded_before_it_means_no_receipt(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        self._refund(order)
        mark_shipped(order)

        with mydata_enabled(), FakeAade() as aade:
            with pytest.raises(ReceiptNotIssuable, match="refunded in full"):
                generate_invoice(order)
            generate_order_invoice(order.id)

        assert not Invoice.objects.filter(order=order).exists()
        assert aade.sent == []

    def test_a_receipt_that_exists_is_unaffected_by_a_later_full_refund(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade():
            invoice = registered_receipt_of(order)
            self._refund(order)

            assert generate_invoice(order).pk == invoice.pk
        assert Invoice.objects.get(order=order).total == eur("100.00")


class TestTheReceiptRowIsTheCutOff:
    """ONE cut-off moment: the receipt row's creation. A new receipt nets
    what was returned before it; a row that exists keeps its figures and is
    never recomputed; credits cover what came after."""

    @pytest.fixture(autouse=True)
    def _stripe(self):
        with FakeStripeRefunds():
            yield

    def _failed_render(self, order):
        """Issue the receipt with a render that dies after the row was
        committed (the row exists, with no document)."""
        mark_shipped(order)
        with (
            mydata_enabled(),
            patch(
                "order.accounting.receipt_render.render_pdf_bytes",
                side_effect=RuntimeError("x"),
            ),
            pytest.raises(RuntimeError),
        ):
            generate_invoice(order)
        invoice = Invoice.objects.get(order=order)
        assert not invoice.has_document()
        return invoice

    def test_a_refund_after_a_failed_render_is_credited_not_netted(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        RefundService.refund_order(order, amount=eur("30.00"))
        invoice = self._failed_render(order)
        assert invoice.total == eur("70.00")
        RefundService.refund_order(order, amount=eur("20.00"))

        with mydata_enabled(), FakeAade() as aade:
            generate_invoice(order)
            send_invoice_to_mydata(order.id)

        invoice.refresh_from_db()
        assert invoice.total == eur("70.00")
        [receipt] = aade.receipts
        assert receipt.gross == Decimal("70.00")
        [credit] = credits_of(order)
        assert credit.total == eur("20.00")
        assert [c.gross for c in aade.credits] == [Decimal("20.00")]

    def test_force_on_an_unregistered_row_behaves_the_same(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        RefundService.refund_order(order, amount=eur("30.00"))
        with mydata_enabled(), FakeAade():
            mark_shipped(order)
            generate_invoice(order)
            RefundService.refund_order(order, amount=eur("20.00"))

            invoice = generate_invoice(order, force=True)

            assert invoice.total == eur("70.00")
            send_invoice_to_mydata(order.id)
            assert [c.total for c in credits_of(order)] == [eur("20.00")]

    def test_a_full_refund_before_a_retried_row_is_refused(self):
        """A row left by an older release, issued for the full total, whose
        order was then refunded in full before the retry: no zero receipt."""

        order = paid_receipt_order(lines=(("24", "100.00"),))
        invoice = self._failed_render(order)
        RefundService.refund_order(order)
        # The row is later than the refund (an older release's row).
        Invoice.objects.filter(pk=invoice.pk).update(
            created_at=invoice.created_at + timedelta(days=1)
        )

        with mydata_enabled(), FakeAade() as aade:
            with pytest.raises(ReceiptNotIssuable, match="refunded in full"):
                generate_invoice(order)
            with pytest.raises(ReceiptNotIssuable, match="refunded in full"):
                generate_invoice(order, force=True)

        assert aade.sent == []

    def test_a_refund_after_the_row_never_triggers_the_guard(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        self._failed_render(order)
        RefundService.refund_order(order)

        with mydata_enabled(), FakeAade() as aade:
            generate_invoice(order)
            send_invoice_to_mydata(order.id)

        [receipt] = aade.receipts
        assert receipt.gross == Decimal("100.00")
        assert [c.total for c in credits_of(order)] == [eur("100.00")]

    def test_a_registered_receipt_is_frozen(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade():
            invoice = registered_receipt_of(order)
            RefundService.refund_order(order)

            assert generate_invoice(order, force=True).total == eur("100.00")
        assert invoice.mydata_mark
