"""The admin's withdrawal pages (``order.admin.withdrawal``), driven through
their real URLs: staff read statements and move their status, and nothing
else of a statement can be changed."""

from __future__ import annotations

from uuid import uuid4

import pytest
import stripe
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import AdminSite
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.test import Client, RequestFactory
from django.urls import reverse
from djmoney.money import Money
from rest_framework import status

from order.admin.withdrawal import OrderWithdrawalAdmin
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.enum.withdrawal import (
    OrderWithdrawalRefundedBy,
    OrderWithdrawalStatus,
)
from order.factories import PaymentTransactionFactory
from order.models import Order, OrderWithdrawal, PaymentTransaction
from order.models.refund_attempt import RefundAttempt, RefundAttemptStatus
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.withdrawals import (
    accepted_statement,
    delivered_to_the_customer,
    stripe_withdrawal_order,
    withdrawal_order,
)
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

CHANGELIST = "admin:order_orderwithdrawal_changelist"


@pytest.fixture
def staff():
    return UserAccountFactory(admin=True)


@pytest.fixture
def client(staff):
    client = Client()
    client.force_login(
        staff, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client


@pytest.fixture
def statement() -> OrderWithdrawal:
    order = withdrawal_order(2)
    return WithdrawalService.submit(
        order,
        key=uuid4(),
        full_name="Maria Papadopoulou",
        lines=[(order.items.get().pk, 2)],
    )


def _url(withdrawal: OrderWithdrawal, name: str) -> str:
    return reverse(f"admin:order_orderwithdrawal_{name}", args=[withdrawal.pk])


def _act(client: Client, withdrawal, name: str, **data):
    response = client.post(
        _url(withdrawal, name), {"_form_submitted": "true", **data}
    )
    withdrawal.refresh_from_db()
    return response


def _open_units(withdrawal: OrderWithdrawal) -> int:
    eligibility = WithdrawalService.eligibility(withdrawal.order)
    if eligibility is None:
        return 0
    return sum(line.quantity for line in eligibility.lines)


class TestActions:
    def test_accept_moves_the_status_and_no_money(
        self, client, staff, statement
    ):
        response = _act(client, statement, "accept_withdrawal")

        assert response["HX-Redirect"] == _url(statement, "change")
        assert statement.status == OrderWithdrawalStatus.ACCEPTED
        assert statement.order.payment_status == PaymentStatus.COMPLETED
        assert not PaymentTransaction.objects.filter(
            order=statement.order
        ).exists()
        assert LogEntry.objects.filter(
            user=staff, object_id=str(statement.pk)
        ).exists()
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            'Withdrawal accepted. No money was refunded: use "Refund this statement".'
        ]

    def test_accept_closes_statement_when_lines_already_refunded_in_full(
        self, client, staff, statement
    ):
        order = statement.order
        item = statement.items.get().order_item
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            provider="acs_cod",
            provider_reference=f"VOUCHER-PRE-{order.pk}",
            amount=order.amount_due,
        )
        RefundService.refund_order(
            order,
            lines=[(item, item.quantity)],
            repayment_reference="bank-pre-accept",
        )

        response = _act(client, statement, "accept_withdrawal")

        assert response["HX-Redirect"] == _url(statement, "change")
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        assert statement.refunded_by == OrderWithdrawalRefundedBy.REFUNDS
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            (
                "Withdrawal accepted and marked as refunded: its items were "
                "already refunded in full."
            )
        ]
        log = LogEntry.objects.filter(
            user=staff, object_id=str(statement.pk)
        ).latest("pk")
        assert "already refunded in full" in log.change_message

    def test_accept_works_on_an_order_that_cannot_be_valued(
        self, client, statement
    ):
        """Every unit is refunded, but the line discounts no longer add up
        to the order's: the accept stands and nothing is closed."""
        order = statement.order
        item = statement.items.get().order_item
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            provider="acs_cod",
            provider_reference=f"VOUCHER-PRE-{order.pk}",
            amount=order.amount_due,
        )
        RefundService.refund_order(
            order,
            lines=[(item, item.quantity)],
            repayment_reference="bank-pre-accept",
        )
        order.items.update(discount_allocation=Money("1.00", "EUR"))

        response = _act(client, statement, "accept_withdrawal")

        assert response["HX-Redirect"] == _url(statement, "change")
        assert statement.status == OrderWithdrawalStatus.ACCEPTED
        assert statement.refunded_by == ""

    def test_reject_keeps_the_note_and_frees_the_units(self, client, statement):
        assert _open_units(statement) == 0

        _act(client, statement, "reject_withdrawal", note="Sent too late")

        assert statement.status == OrderWithdrawalStatus.REJECTED
        assert statement.staff_note == "Sent too late"
        assert _open_units(statement) == 2

    def test_reject_needs_a_note(self, client, statement):
        response = _act(client, statement, "reject_withdrawal", note="")

        assert response.status_code == status.HTTP_200_OK
        assert "HX-Redirect" not in response
        assert statement.status == OrderWithdrawalStatus.SUBMITTED

    def test_refunded_follows_a_refund_made_for_the_statement(
        self, client, statement
    ):
        _act(client, statement, "accept_withdrawal")
        order = statement.order
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            provider="acs_cod",
            provider_reference=f"VOUCHER-{order.pk}",
            amount=order.amount_due,
        )
        RefundService.refund_order(
            order,
            lines=[(statement.items.get().order_item, 2)],
            repayment_reference="bank-1",
            withdrawal=statement,
        )

        # The refund settled, so the statement moved by itself.
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED

    def test_staff_mark_it_refunded_for_money_paid_back_elsewhere(
        self, client, statement
    ):
        # A refund made in the provider's dashboard names no statement.
        _act(client, statement, "accept_withdrawal")

        response = _act(client, statement, "mark_withdrawal_refunded")

        assert statement.status == OrderWithdrawalStatus.REFUNDED
        assert [str(m) for m in get_messages(response.wsgi_request)][-1] == (
            "Withdrawal marked as refunded."
        )

    def test_a_move_that_does_not_exist_says_so(self, client, statement):
        response = _act(client, statement, "mark_withdrawal_refunded")

        assert statement.status == OrderWithdrawalStatus.SUBMITTED
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            "A withdrawal that is Submitted cannot become Refunded."
        ]

    def test_opening_an_action_does_not_run_it(self, client, statement):
        response = client.get(_url(statement, "accept_withdrawal"))

        statement.refresh_from_db()
        assert response.status_code == status.HTTP_200_OK
        assert statement.status == OrderWithdrawalStatus.SUBMITTED


class TestPages:
    def test_the_statement_page_shows_what_was_sent(self, client, statement):
        response = client.get(_url(statement, "change"))

        assert response.status_code == status.HTTP_200_OK
        page = response.content.decode()
        assert "Maria Papadopoulou" in page
        assert statement.items.get().order_item.product_name in page

    def test_the_order_page_shows_its_statements(self, client, statement):
        response = client.get(
            reverse("admin:order_order_change", args=[statement.order_id])
        )

        assert response.status_code == status.HTTP_200_OK
        assert _url(statement, "change") in response.content.decode()

    def test_a_statement_is_neither_added_nor_deleted(self, client, statement):
        added = client.get(reverse("admin:order_orderwithdrawal_add"))
        deleted = client.post(_url(statement, "delete"), {"post": "yes"})

        assert added.status_code == status.HTTP_403_FORBIDDEN
        assert deleted.status_code == status.HTTP_403_FORBIDDEN
        assert OrderWithdrawal.objects.filter(pk=statement.pk).exists()

    def test_the_list_filters_by_status(self, client, statement):
        other_order = withdrawal_order(1)
        other = WithdrawalService.submit(
            other_order,
            key=uuid4(),
            full_name="Nikos Georgiou",
            lines=[(other_order.items.get().pk, 1)],
        )
        WithdrawalService.accept(other)

        response = client.get(
            reverse(CHANGELIST),
            {"status__exact": OrderWithdrawalStatus.ACCEPTED},
        )

        assert response.status_code == status.HTTP_200_OK
        assert list(response.context["cl"].result_list) == [other]


class TestRefundThisStatement:
    """ "Refund this statement": the order's "Return and refund" for one
    accepted statement, driven through its real page."""

    @pytest.fixture
    def order(self):
        return delivered_to_the_customer(stripe_withdrawal_order(3, 2))

    @pytest.fixture
    def first(self, order):
        return order.items.order_by("pk")[0]

    @pytest.fixture
    def second(self, order):
        return order.items.order_by("pk")[1]

    @staticmethod
    def _post_refund(client, statement, **data):
        return _act(
            client,
            statement,
            "refund_withdrawal",
            reason="RETURNED",
            **data,
        )

    def test_it_is_the_second_detail_action(self):
        assert OrderWithdrawalAdmin.actions_detail[:2] == [
            "accept_withdrawal",
            "refund_withdrawal",
        ]

    def test_an_accepted_statement_with_units_left_offers_it(
        self, client, order, first
    ):
        statement = accepted_statement(order, (first, 2))

        response = client.get(_url(statement, "refund_withdrawal"))

        assert response.status_code == status.HTTP_200_OK

    def test_a_statement_not_yet_accepted_is_refused(
        self, client, order, first
    ):
        statement = WithdrawalService.submit(
            order,
            key=uuid4(),
            full_name="Maria Papadopoulou",
            lines=[(first.pk, 1)],
        )

        response = client.get(_url(statement, "refund_withdrawal"))

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_a_rejected_statement_is_refused(self, client, order, first):
        statement = accepted_statement(order, (first, 1))
        WithdrawalService.reject(statement, "Sent too late")

        response = client.get(_url(statement, "refund_withdrawal"))

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_a_statement_with_no_units_left_to_refund_is_refused(
        self, client, order, first
    ):
        statement = accepted_statement(order, (first, 1))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(first, 1)], withdrawal=statement
            )
        statement.refresh_from_db()

        response = client.get(_url(statement, "refund_withdrawal"))

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_a_restock_made_first_does_not_use_up_the_room(
        self, client, order, first
    ):
        """The goods usually come back before the money."""
        statement = accepted_statement(order, (first, 1))
        WithdrawalService.record_restock(order, statement.pk, {first.pk: 1})

        response = client.get(_url(statement, "refund_withdrawal"))

        assert response.status_code == status.HTTP_200_OK

    def test_an_order_with_nothing_left_to_refund_is_refused(
        self, client, order, first
    ):
        """A statement whose order has refunded everything it was paid is
        not offered, as the order's own action is not."""
        statement = accepted_statement(order, (first, 1))
        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=None)

        response = client.get(_url(statement, "refund_withdrawal"))

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_a_user_who_may_not_change_orders_is_refused(self, order, first):
        statement = accepted_statement(order, (first, 1))
        request = RequestFactory().get("/")
        request.user = UserAccountFactory(is_staff=True, is_superuser=False)
        model_admin = OrderWithdrawalAdmin(OrderWithdrawal, AdminSite())

        assert not model_admin.has_refund_withdrawal_permission(
            request, statement.pk
        )

    def test_the_dialog_offers_only_the_statements_lines_filled_in(
        self, client, order, first, second
    ):
        statement = accepted_statement(order, (first, 2))

        response = client.get(_url(statement, "refund_withdrawal"))

        form = response.context["form"]
        assert form.items == [first]
        line = form.fields[f"quantity_{first.pk}"]
        assert (line.max_value, line.initial) == (2, 2)
        assert f"quantity_{second.pk}" not in form.fields
        for name in ("amount", "retry_pending", "withdrawal"):
            assert name not in form.fields

    def test_the_dialog_offers_what_the_statement_has_left(
        self, client, order, first
    ):
        statement = accepted_statement(order, (first, 3))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(first, 1)], withdrawal=statement
            )

        response = client.get(_url(statement, "refund_withdrawal"))

        line = response.context["form"].fields[f"quantity_{first.pk}"]
        assert (line.max_value, line.initial) == (2, 2)

    def test_posting_it_refunds_for_the_statement_and_marks_it_refunded(
        self, client, staff, order, first
    ):
        statement = accepted_statement(order, (first, 2))

        with FakeStripeRefunds() as stripe_api:
            response = self._post_refund(
                client, statement, **{f"quantity_{first.pk}": "2"}
            )

        assert response["HX-Redirect"] == _url(statement, "change")
        assert stripe_api.amounts == [2000]
        [attempt] = RefundAttempt.objects.filter(order=order)
        assert attempt.withdrawal_id == statement.pk
        assert attempt.status == RefundAttemptStatus.SETTLED
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            f"Order {order.pk} refunded €20.00.",
            (
                "Did the goods come back? "
                'Use "Restock returned items" to put them back in stock.'
            ),
            "The withdrawal statement is marked as refunded.",
        ]

    def test_the_refund_is_logged_on_the_order(
        self, client, staff, order, first
    ):
        statement = accepted_statement(order, (first, 1))

        with FakeStripeRefunds():
            self._post_refund(
                client, statement, **{f"quantity_{first.pk}": "1"}
            )

        entry = LogEntry.objects.get(
            user=staff,
            content_type=ContentType.objects.get_for_model(Order),
            object_id=str(order.pk),
        )
        assert entry.change_message == (
            "Refunded €10.00 of €10.00: Returned by the customer "
            f"(withdrawal statement {statement.pk})"
        )

    def test_the_restock_option_records_the_units_on_the_statement(
        self, client, order, first
    ):
        statement = accepted_statement(order, (first, 2))

        with FakeStripeRefunds():
            response = self._post_refund(
                client,
                statement,
                restock="on",
                **{f"quantity_{first.pk}": "2"},
            )

        assert statement.items.get().restocked == 2
        first.refresh_from_db()
        assert first.refunded_quantity == 2
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        assert "2 units put back in stock." in " ".join(
            str(m) for m in get_messages(response.wsgi_request)
        )

    def test_part_of_the_statement_leaves_it_accepted(
        self, client, order, first
    ):
        statement = accepted_statement(order, (first, 3))

        with FakeStripeRefunds():
            self._post_refund(
                client, statement, **{f"quantity_{first.pk}": "2"}
            )

        assert statement.status == OrderWithdrawalStatus.ACCEPTED
        # The rest is still offered.
        response = client.get(_url(statement, "refund_withdrawal"))
        line = response.context["form"].fields[f"quantity_{first.pk}"]
        assert line.max_value == 1

    def test_a_refund_whose_result_is_unknown_leaves_it_accepted(
        self, client, order, first
    ):
        statement = accepted_statement(order, (first, 2))

        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            response = self._post_refund(
                client, statement, **{f"quantity_{first.pk}": "2"}
            )

        [attempt] = RefundAttempt.objects.filter(order=order)
        assert attempt.status == RefundAttemptStatus.PENDING
        assert attempt.withdrawal_id == statement.pk
        assert statement.status == OrderWithdrawalStatus.ACCEPTED
        assert response["HX-Redirect"] == _url(statement, "change")

    def test_more_units_than_the_statement_has_left_are_refused(
        self, client, order, first
    ):
        statement = accepted_statement(order, (first, 1))

        with FakeStripeRefunds() as stripe_api:
            response = self._post_refund(
                client, statement, **{f"quantity_{first.pk}": "2"}
            )

        assert response.status_code == status.HTTP_200_OK
        assert "HX-Redirect" not in response
        assert stripe_api.calls == []
        assert not RefundAttempt.objects.filter(order=order).exists()

    def test_nothing_chosen_is_refused(self, client, order, first):
        statement = accepted_statement(order, (first, 1))

        with FakeStripeRefunds() as stripe_api:
            response = self._post_refund(client, statement)

        assert "HX-Redirect" not in response
        assert stripe_api.calls == []

    def test_a_line_that_is_not_on_the_statement_cannot_be_posted(
        self, client, order, first, second
    ):
        statement = accepted_statement(order, (first, 1))

        with FakeStripeRefunds() as stripe_api:
            self._post_refund(
                client,
                statement,
                **{f"quantity_{first.pk}": "1", f"quantity_{second.pk}": "1"},
            )

        # Units for a line the dialog does not offer refuse the whole
        # dialog: nothing is paid.
        assert stripe_api.calls == []
        assert not RefundAttempt.objects.filter(order=order).exists()
