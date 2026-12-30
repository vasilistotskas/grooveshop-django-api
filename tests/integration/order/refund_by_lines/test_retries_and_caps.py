"""A retry under the same key, and what a line or a rate can still take."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
import stripe
from django import forms

from order.accounting.credit_documents import (
    CreditExceedsReceiptError,
    credit_breakdown,
)
from order.admin.forms import ReturnOrderForm
from order.enum.status import PaymentStatus
from order.exceptions import PaymentError
from order.factories import PaymentTransactionFactory
from order.models import (
    CreditAllocation,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptStatus,
    RefundReason,
)
from order.payments.stored_value import StoredValues
from order.refunds.refund_lines import held_shipping, plan_pieces
from order.refunds.service import RefundService
from tests.integration.order.refund_by_lines.support import (
    CAT_13,
    allocated_lines,
    category_gross,
    dialog_request,
    euros,
    issue_receipt,
    lines_order,
    sold_item,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestARetryUnderTheSameKey:
    def test_the_named_request_is_resumed_under_its_own_key(self):
        order = lines_order()
        item = sold_item(order, "13")

        with mydata_enabled(), FakeAade() as aade:
            issue_receipt(order)
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
                first = RefundService.refund_order(order, lines=[(item, 1)])
            assert first.declined["outcome_unknown"] is True
            [pending] = order.refund_attempts.all()
            assert pending.status == RefundAttemptStatus.PENDING

            with FakeStripeRefunds() as stripe_api:
                again = RefundService.refund_order(
                    order, retry_request_id=pending.request_id
                )

        assert again.complete
        [attempt] = order.refund_attempts.all()
        assert attempt.pk == pending.pk
        assert stripe_api.keys == [f"refund-{pending.idempotency_key}"]
        assert attempt.allocations.count() == 1
        [credit] = aade.credits
        assert category_gross(credit) == {CAT_13: Decimal("40.00")}

    def test_the_same_lines_while_a_refund_is_pending_are_not_paid_twice(self):
        order = lines_order()
        item = sold_item(order, "13")

        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(order, lines=[(item, 1)])
        with (
            FakeStripeRefunds() as stripe_api,
            pytest.raises(PaymentError, match="already paid back"),
        ):
            RefundService.refund_order(order, lines=[(item, 1)])

        assert stripe_api.calls == []
        assert order.refund_attempts.count() == 1

    def test_a_retry_names_a_pending_request_and_nothing_else(self):
        order = lines_order()
        item = sold_item(order, "13")
        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(order, lines=[(item, 1)])
        [pending] = order.refund_attempts.all()

        with FakeStripeRefunds() as stripe_api:
            with pytest.raises(PaymentError, match="no lines"):
                RefundService.refund_order(
                    order,
                    lines=[(item, 1)],
                    retry_request_id=pending.request_id,
                )
            with pytest.raises(PaymentError, match="no pending refund"):
                RefundService.refund_order(order, retry_request_id=uuid.uuid4())

        assert stripe_api.calls == []

    def test_other_lines_of_the_same_amount_are_not_a_retry(self):
        order = lines_order(lines=(("24", "40.00", 1), ("13", "40.00", 1)))

        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(
                order, lines=[(sold_item(order, "24"), 1)]
            )
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 1)]
            )

        assert len(order.refund_attempts.all()) == 2
        assert len(stripe_api.keys) == 1
        assert (
            stripe_api.keys[0]
            != f"refund-{order.refund_attempts.first().idempotency_key}"
        )

    def test_a_lines_attempt_is_not_the_retry_of_a_bare_amount(self):
        order = lines_order()

        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 1)]
            )
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=euros("40.00"))

        assert order.refund_attempts.count() == 2
        assert len(stripe_api.calls) == 1


class TestNoLinePassesWhatWasSold:
    def test_a_line_cannot_be_refunded_twice(self):
        order = lines_order()
        item = sold_item(order, "13")

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, lines=[(item, 1)])
            with pytest.raises(PaymentError, match="already paid back"):
                RefundService.refund_order(order, lines=[(item, 1)])

        assert len(stripe_api.calls) == 1

    def test_more_units_than_were_sold_are_refused(self):
        order = lines_order(lines=(("13", "10.00", 2),))

        with (
            FakeStripeRefunds() as stripe_api,
            pytest.raises(PaymentError, match="2 were sold"),
        ):
            RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 3)]
            )

        assert stripe_api.calls == []
        assert not RefundAttempt.objects.filter(order=order).exists()

    def test_units_of_a_declined_attempt_can_be_refunded_again(self):
        order = lines_order()
        item = sold_item(order, "13")

        with FakeStripeRefunds(fail_with=stripe.InvalidRequestError("no", "x")):
            RefundService.refund_order(order, lines=[(item, 1)])
        with FakeStripeRefunds():
            result = RefundService.refund_order(order, lines=[(item, 1)])

        assert result.complete

    def test_a_line_of_another_order_is_refused(self):
        order = lines_order()
        other = lines_order(payment_id="pi_other")

        with (
            FakeStripeRefunds(),
            pytest.raises(PaymentError, match="not on this order"),
        ):
            RefundService.refund_order(
                order, lines=[(sold_item(other, "13"), 1)]
            )

    def test_an_amount_is_not_given_with_lines(self):
        order = lines_order()

        with FakeStripeRefunds(), pytest.raises(PaymentError):
            RefundService.refund_order(
                order,
                amount=euros("1.00"),
                lines=[(sold_item(order, "13"), 1)],
            )

    def test_what_the_ledger_holds_still_caps_the_refund(self):
        order = lines_order()

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=euros("70.00"))
            with pytest.raises(PaymentError, match="cannot exceed"):
                RefundService.refund_order(
                    order, lines=[(sold_item(order, "13"), 1)]
                )

        assert len(stripe_api.calls) == 1


class TestTheCumulativeCapPerRate:
    def test_a_rate_the_receipt_no_longer_holds_is_refused_before_money_moves(
        self,
    ):
        order = lines_order()

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds() as api:
            issue_receipt(order)
            # A goodwill 50.00 takes 30.00 of the 24% and 20.00 of the 13%.
            RefundService.refund_order(order, amount=euros("50.00"))
            with pytest.raises(PaymentError, match="goodwill refund"):
                RefundService.refund_order(
                    order, lines=[(sold_item(order, "13"), 1)]
                )
            # The goodwill route the message names still works.
            RefundService.refund_order(order, amount=euros("40.00"))

        assert len(api.calls) == 2
        assert order.refund_attempts.count() == 2
        assert not allocated_lines().exists()
        assert len(aade.credits) == 2

    def test_pending_line_allocations_count_against_the_receipt(self):
        order = lines_order(lines=(("24", "60.00", 1), ("13", "20.00", 3)))
        item = sold_item(order, "13")

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds() as api:
            issue_receipt(order)
            # 20.00 goodwill: 10.00 of the 24% and 10.00 of the 13%.
            RefundService.refund_order(order, amount=euros("20.00"))
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
                RefundService.refund_order(order, lines=[(item, 1)])
            # The 13% holds 60.00; 10.00 credited and 20.00 pending leave
            # 30.00, which two more units (40.00) do not fit. They would
            # fit were the claim in flight released: the refund waits.
            with pytest.raises(PaymentError, match="waiting for"):
                RefundService.refund_order(order, lines=[(item, 2)])
        assert len(api.calls) == 1
        assert len(aade.credits) == 1

    def test_before_the_receipt_the_order_lines_are_the_headroom(self):
        order = lines_order()

        with FakeStripeRefunds() as api:
            # A goodwill 50.00 takes 30.00 of the 24% and 20.00 of the 13%.
            RefundService.refund_order(order, amount=euros("50.00"))
            # The 13% item (40.00) no longer fits what its rate holds, with
            # no receipt either: the order's own VAT lines are the room.
            with pytest.raises(PaymentError, match="holds only"):
                RefundService.refund_order(
                    order, lines=[(sold_item(order, "13"), 1)]
                )
            # The goodwill route the message names still works.
            result = RefundService.refund_order(order, amount=euros("40.00"))

        assert result.complete
        assert len(api.calls) == 2
        assert not allocated_lines().exists()

    def test_credit_breakdown_refuses_a_rate_past_what_it_holds(self):
        receipt = [
            {
                "rate": "24.00",
                "subtotal": "48.39",
                "vat": "11.61",
                "gross": "60.00",
            },
            {
                "rate": "13.00",
                "subtotal": "35.40",
                "vat": "4.60",
                "gross": "40.00",
            },
        ]
        prior = [
            [
                {
                    "rate": "13.00",
                    "subtotal": "26.55",
                    "vat": "3.45",
                    "gross": "30.00",
                },
            ]
        ]

        with pytest.raises(CreditExceedsReceiptError):
            credit_breakdown(
                receipt,
                prior,
                Decimal("20.00"),
                {Decimal("13.00"): Decimal("20.00")},
            )

    def test_credit_breakdown_follows_the_allocation(self):
        receipt = [
            {
                "rate": "24.00",
                "subtotal": "48.39",
                "vat": "11.61",
                "gross": "60.00",
            },
            {
                "rate": "13.00",
                "subtotal": "35.40",
                "vat": "4.60",
                "gross": "40.00",
            },
        ]

        rows = credit_breakdown(
            receipt, [], Decimal("40.00"), {Decimal("13.00"): Decimal("40.00")}
        )

        assert rows == [
            {
                "rate": "13.00",
                "subtotal": "35.40",
                "vat": "4.60",
                "gross": "40.00",
            }
        ]


def _two_charges(order, first: str, second: str) -> None:
    """The order paid in two payments instead of one."""
    order.payment_transactions.all().delete()
    for reference, amount in (("pi_first", first), ("pi_second", second)):
        PaymentTransactionFactory(
            order=order, amount=euros(amount), provider_reference=reference
        )


class _SecondCallRefused(FakeStripeRefunds):
    """Stripe refuses the second refund call, and every one after it, until
    ``refusing`` is switched off (one Stripe, so refund ids never repeat)."""

    refusing = True

    def _create(self, **kwargs):
        if self.refusing and len(self.calls) >= 1:
            self.calls.append(kwargs)
            raise stripe.InvalidRequestError("no", "x")
        return super()._create(**kwargs)


class TestAValueIsHeldNotACountOfUnits:
    def test_a_line_split_over_two_charges_keeps_the_declined_part_on_offer(
        self, order_admin, staff
    ):
        order = lines_order(lines=(("13", "100.00", 1),))
        _two_charges(order, "60.00", "40.00")
        item = sold_item(order, "13")

        with _SecondCallRefused() as api:
            result = RefundService.refund_order(order, lines=[(item, 1)])
            assert not result.complete
            assert result.refunded == euros("60.00")
            # 60.00 came back, so the line is still offered, for what is
            # left.
            form = ReturnOrderForm(dialog_request(staff, {}), order.pk)
            field = form.fields[f"quantity_{item.pk}"]
            assert isinstance(field, forms.IntegerField)
            assert field.max_value == 1
            assert "€40.00 left to refund" in str(field.help_text)
            # Asking for it again claims what is left, not the whole line.
            api.refusing = False
            again = RefundService.refund_order(order, lines=[(item, 1)])
        assert again.complete
        assert again.refunded == euros("40.00")
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED

    def test_the_dialog_does_not_restock_a_refund_that_was_not_made_in_full(
        self, order_admin, staff
    ):
        order = lines_order(lines=(("13", "100.00", 1),))
        _two_charges(order, "60.00", "40.00")
        item = sold_item(order, "13")
        request = dialog_request(
            staff,
            {
                f"quantity_{item.pk}": "1",
                "restock": "on",
                "reason": RefundReason.RETURNED,
            },
        )

        with _SecondCallRefused():
            order_admin.refund_payment(request, object_id=order.pk)

        item.refresh_from_db()
        assert item.refunded_quantity == 0

    def test_a_later_request_of_the_same_units_pays_its_own_quote(self):
        # Two units at 50.00; the charges are 30.00 and 70.00.
        order = lines_order(lines=(("13", "50.00", 2),))
        _two_charges(order, "30.00", "70.00")
        item = sold_item(order, "13")

        with _SecondCallRefused() as api:
            first = RefundService.refund_order(order, lines=[(item, 1)])
            assert not first.complete
            assert first.refunded == euros("30.00")
            api.refusing = False
            # Same units again: quoted at what is left of the first unit,
            # then at the whole second unit. Never the declined share's old
            # claim, never a request that reports complete for a quote it
            # did not pay.
            paid = [
                RefundService.refund_order(order, lines=[(item, 1)])
                for _ in range(2)
            ]

        assert [r.refunded for r in paid] == [euros("20.00"), euros("50.00")]
        assert all(r.complete for r in paid)
        assert api.amounts[-2:] == [2000, 5000]
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        # Nothing is held twice.
        rows = CreditAllocation.objects.counting().filter(
            order=order, item__isnull=False
        )
        assert sum(r.amount.amount for r in rows) == Decimal("100.00")

    def test_card_pending_and_gift_card_declined_retries_the_card_only(self):
        order = lines_order(lines=(("13", "100.00", 1),), gift="60.00")
        item = sold_item(order, "13")

        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            first = RefundService.refund_order(order, lines=[(item, 1)])
        assert first.declined["outcome_unknown"] is True
        card, gift = order.refund_attempts.order_by("id")
        assert card.status == RefundAttemptStatus.PENDING
        assert gift.status == RefundAttemptStatus.DECLINED

        with FakeStripeRefunds() as api:
            again = RefundService.refund_order(
                order, retry_request_id=card.request_id
            )
            # The gift-card part freed its value, so a new request of the
            # line covers what is left.
            rest = RefundService.refund_order(order, lines=[(item, 1)])

        assert again.complete
        assert api.keys == [f"refund-{card.idempotency_key}"]
        assert rest.stored == euros("60.00")
        assert StoredValues.stored_value(order).returned == Decimal("60.00")

    def test_shipping_split_across_shares_keeps_what_is_left_on_offer(self):
        order = lines_order(shipping="10.00")
        _two_charges(order, "5.00", "105.00")

        with _SecondCallRefused() as api:
            RefundService.refund_order(order, include_shipping=True)
            api.refusing = False
            self._stripe = api

        # 5.00 of the 6.00 shipping at 24% went back; the rest is still owed.
        assert held_shipping(order) == {Decimal("24.00"): Decimal("5.00")}
        left = plan_pieces(order, {}, include_shipping=True, withdrawal=None)
        assert [(p.rate, p.amount) for p in left] == [
            (Decimal("24.00"), Decimal("1.00")),
            (Decimal("13.00"), Decimal("4.00")),
        ]
        with self._stripe:
            result = RefundService.refund_order(order, include_shipping=True)
        assert result.complete
        assert result.refunded == euros("5.00")
        assert sum(held_shipping(order).values()) == Decimal("10.00")
        with pytest.raises(PaymentError, match="already refunded"):
            plan_pieces(order, {}, include_shipping=True, withdrawal=None)
