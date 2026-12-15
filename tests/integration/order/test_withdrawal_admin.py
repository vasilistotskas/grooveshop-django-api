"""The admin's withdrawal pages (``order.admin.withdrawal``), driven through
their real URLs: staff read statements and move their status, and nothing
else of a statement can be changed."""

from __future__ import annotations

from uuid import uuid4

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from rest_framework import status

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.enum.withdrawal import OrderWithdrawalStatus
from order.factories import PaymentTransactionFactory
from order.models import OrderWithdrawal, PaymentTransaction
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService
from tests.utils.withdrawals import withdrawal_order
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

        _act(client, statement, "mark_withdrawal_refunded")

        assert statement.status == OrderWithdrawalStatus.REFUNDED

    def test_refunded_waits_for_a_refund_made_for_the_statement(
        self, client, statement
    ):
        _act(client, statement, "accept_withdrawal")

        response = _act(client, statement, "mark_withdrawal_refunded")

        assert statement.status == OrderWithdrawalStatus.ACCEPTED
        assert [str(m) for m in get_messages(response.wsgi_request)][-1] == (
            "The refunds made for this statement do not cover it yet."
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
