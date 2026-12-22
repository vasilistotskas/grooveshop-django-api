"""Refunding order lines: the amount from the frozen figures, and the myDATA
11.4 credit that carries exactly those lines' VAT rates.

Before this a refund was an amount, and its credit document spread it over
the receipt's rates in proportion, so returning one 13% item of a 24%/13%
order credited both rates. A refund by lines
(``RefundService.refund_order(lines=..., include_shipping=...)``) stores the
lines as its own credit allocation rows and the credit follows them. A bare amount is
a goodwill refund and stays in proportion.

Only the boundaries are faked: AADE (``FakeAade``), Stripe
(``FakeStripeRefunds``) and Viva (``FakeVivaApi``).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from order.enum.status import PaymentStatus
from order.exceptions import PaymentError
from order.models import (
    Order,
    RetailCredit,
)
from order.models.refund_attempt import (
    RefundReason,
)
from order.refunds.service import RefundService
from tests.integration.order.refund_by_lines.support import (
    CAT_13,
    CAT_24,
    category_gross,
    euros,
    issue_receipt,
    lines_order,
    sold_item,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestAReturnedItemIsCreditedAtItsOwnRate:
    def test_one_13_percent_item_of_a_mixed_order_credits_13_only(self):
        order = lines_order()

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            invoice = issue_receipt(order)
            result = RefundService.refund_order(
                order,
                lines=[(sold_item(order, "13"), 1)],
                reason_code=RefundReason.RETURNED,
            )

        assert result.complete
        assert result.value_returned == euros("40.00")
        [credit] = aade.credits
        assert credit.invoice_type == "11.4"
        assert credit.correlated is None
        assert category_gross(credit) == {CAT_13: Decimal("40.00")}
        assert credit.net == Decimal("35.40")
        assert credit.vat == Decimal("4.60")
        [stored] = RetailCredit.objects.filter(order=order)
        assert [Decimal(row["rate"]) for row in stored.vat_breakdown] == [
            Decimal(13)
        ]
        assert stored.invoice == invoice

    def test_the_24_percent_item_credits_24_only(self):
        order = lines_order()

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            issue_receipt(order)
            RefundService.refund_order(
                order,
                lines=[(sold_item(order, "24"), 1)],
                reason_code=RefundReason.DAMAGED,
            )

        [credit] = aade.credits
        assert category_gross(credit) == {CAT_24: Decimal("60.00")}

    def test_both_items_back_credit_the_whole_receipt_exactly(self):
        order = lines_order()

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            invoice = issue_receipt(order)
            RefundService.refund_order(
                order,
                lines=[
                    (sold_item(order, "24"), 1),
                    (sold_item(order, "13"), 1),
                ],
                reason_code=RefundReason.RETURNED,
            )

        [credit] = aade.credits
        assert category_gross(credit) == {
            CAT_24: Decimal("60.00"),
            CAT_13: Decimal("40.00"),
        }
        assert credit.net == invoice.subtotal.amount
        assert credit.vat == invoice.total_vat.amount
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED

    def test_a_bare_amount_stays_in_proportion_over_the_rates(self):
        order = lines_order()

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            issue_receipt(order)
            RefundService.refund_order(order, amount=euros("40.00"))

        [credit] = aade.credits
        # A goodwill refund names no line, so both rates share it.
        assert category_gross(credit) == {
            CAT_24: Decimal("24.00"),
            CAT_13: Decimal("16.00"),
        }


class TestPartialQuantities:
    def test_units_are_priced_cumulatively_and_add_up_to_the_line(self):
        # 3 x 33.34 = 100.02, refunded one unit at a time.
        order = lines_order(lines=(("13", "33.34", 3),))
        item = sold_item(order, "13")

        with FakeStripeRefunds():
            amounts = [
                RefundService.refund_order(
                    order, lines=[(item, 1)]
                ).value_returned.amount
                for _ in range(3)
            ]

        assert amounts == [Decimal("33.34")] * 3
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED

    def test_a_discounted_line_refunds_what_was_paid_for_it(self):
        order = lines_order(lines=(("13", "10.00", 3), ("24", "20.00", 1)))
        item = sold_item(order, "13")
        # 6.00 off the 30.00 line, frozen on it: 24.00 was paid for it.
        item.discount_allocation = euros("6.00")
        item.save(update_fields=["discount_allocation"])
        Order.objects.filter(pk=order.pk).update(
            discount_amount=euros("6.00"), amount_due=euros("44.00")
        )
        order = Order.objects.get(pk=order.pk)

        with FakeStripeRefunds():
            first = RefundService.refund_order(order, lines=[(item, 1)])
            rest = RefundService.refund_order(order, lines=[(item, 2)])

        assert first.value_returned.amount == Decimal("8.00")
        assert rest.value_returned.amount == Decimal("16.00")

    def test_a_partial_refund_credits_the_units_at_the_lines_rate(self):
        order = lines_order(lines=(("24", "60.00", 1), ("13", "20.00", 2)))

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            issue_receipt(order)
            RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 1)]
            )

        [credit] = aade.credits
        assert category_gross(credit) == {CAT_13: Decimal("20.00")}


class TestShipping:
    def test_shipping_is_split_over_the_rates_the_receipt_splits_it(self):
        order = lines_order(shipping="10.00")

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            issue_receipt(order)
            result = RefundService.refund_order(
                order,
                lines=[(sold_item(order, "13"), 1)],
                include_shipping=True,
            )

        assert result.value_returned == euros("50.00")
        [credit] = aade.credits
        # 10.00 of shipping follows the goods: 6.00 at 24%, 4.00 at 13%.
        assert category_gross(credit) == {
            CAT_13: Decimal("44.00"),
            CAT_24: Decimal("6.00"),
        }

    def test_without_shipping_it_stays_with_the_customer(self):
        order = lines_order(shipping="10.00")

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            issue_receipt(order)
            result = RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 1)]
            )

        assert result.value_returned == euros("40.00")
        assert category_gross(aade.credits[0]) == {CAT_13: Decimal("40.00")}

    def test_shipping_alone_can_be_refunded(self):
        order = lines_order(shipping="10.00")

        with FakeStripeRefunds():
            result = RefundService.refund_order(order, include_shipping=True)

        assert result.value_returned == euros("10.00")

    def test_shipping_is_refunded_once(self):
        order = lines_order(shipping="10.00")

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, include_shipping=True)
            with pytest.raises(PaymentError, match="already refunded"):
                RefundService.refund_order(order, include_shipping=True)

        assert len(stripe_api.calls) == 1

    def test_an_order_with_no_shipping_has_none_to_refund(self):
        order = lines_order()

        with (
            FakeStripeRefunds() as stripe_api,
            pytest.raises(PaymentError, match="no shipping"),
        ):
            RefundService.refund_order(order, include_shipping=True)

        assert stripe_api.calls == []
