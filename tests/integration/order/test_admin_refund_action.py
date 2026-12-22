"""The staff "Refund (amount, reason)" action on an order.

Before it, a return could only be refunded in the PSP dashboard and
relied on a webhook: the admin's "Mark as refunded" moved the order's
status and nothing else. The action goes through
``RefundService.refund_order``, so it is exactly the in-app refund (ledger,
idempotency key, derived status) with a dialog in front of it.

A dialog action is driven with real POST data, not a stub form: Unfold's
``@action(dialog=...)`` wrapper builds its own form from ``request.POST``
and only runs the body once that form validates.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
import stripe
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import AdminSite
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
from django.test import Client, RequestFactory
from django.urls import reverse
from djmoney.money import Money

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.admin.forms import NO_STATEMENT, ReturnOrderForm
from order.admin.order import OrderAdmin
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.enum.withdrawal import OrderWithdrawalStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.models import OrderItem
from order.models.order import Order
from order.models.refund_attempt import RefundAttempt
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService
from pay_way.factories import PayWayFactory
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.withdrawals import (
    accepted_statement,
    delivered_to_the_customer,
    stripe_withdrawal_order,
)
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


@pytest.fixture
def staff_user():
    return UserAccountFactory(is_staff=True, is_superuser=True)


@pytest.fixture
def order_admin():
    return OrderAdmin(Order, AdminSite())


def _post(staff_user, data):
    # ``_form_submitted`` is BaseDialogForm's required hidden field: the
    # rendered dialog posts it, and without it the wrapper treats the
    # request as "open the dialog" and never runs the action.
    request = RequestFactory().post(
        "/admin/order/order/", {"_form_submitted": "true", **data}
    )
    request.user = staff_user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _status(order) -> str:
    return Order.objects.values_list("payment_status", flat=True).get(
        pk=order.pk
    )


def _messages(request) -> list[str]:
    return [str(m) for m in get_messages(request)]


def _delivered_order(captured="100.00", **kwargs):
    kwargs.setdefault("pay_way", PayWayFactory.create_online_payment())
    kwargs.setdefault("status", OrderStatus.DELIVERED)
    kwargs.setdefault("payment_status", PaymentStatus.COMPLETED)
    kwargs.setdefault("payment_id", "pi_admin")
    kwargs.setdefault("amount_due", Money(Decimal(captured), "EUR"))
    order = OrderFactory(num_order_items=0, **kwargs)
    PaymentTransactionFactory(
        order=order,
        amount=Money(Decimal(captured), "EUR"),
        provider_reference="pi_admin",
    )
    return order


def _refunds(order):
    return order.payment_transactions.filter(kind=PaymentTransactionKind.REFUND)


class TestRefundAction:
    def test_it_is_a_detail_action(self, order_admin):
        assert "refund_payment" in order_admin.actions_detail

    def test_a_refund_goes_through_refund_order_and_is_recorded(
        self, order_admin, staff_user
    ):
        order = _delivered_order("100.00")
        request = _post(
            staff_user,
            {
                "amount": "30.00",
                "reason": "RETURNED",
                "note": "One item came back",
            },
        )

        with FakeStripeRefunds() as stripe_api:
            response = order_admin.refund_payment(request, object_id=order.pk)

        # Unfold dialogs navigate via HX-Redirect, not a 302.
        assert response.headers["HX-Redirect"].endswith(
            f"/order/order/{order.pk}/change/"
        )
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        [refund] = _refunds(order)
        assert refund.amount == Money(Decimal("30.00"), "EUR")
        assert refund.description == (
            "Returned by the customer: One item came back"
        )
        assert stripe_api.amounts == [3000]
        [attempt] = order.refund_attempts.all()
        assert stripe_api.keys == [f"refund-{attempt.idempotency_key}"]
        assert _messages(request) == [f"Order {order.pk} refunded €30.00."]

    def test_who_refunded_is_in_the_admin_log(self, order_admin, staff_user):
        order = _delivered_order("100.00")
        request = _post(staff_user, {"amount": "30.00", "reason": "RETURNED"})

        with FakeStripeRefunds():
            order_admin.refund_payment(request, object_id=order.pk)

        entry = LogEntry.objects.get(object_id=str(order.pk))
        assert entry.user_id == staff_user.pk
        assert "30.00" in entry.change_message
        assert "Return" in entry.change_message

    def test_the_rest_can_be_refunded_by_a_second_action(
        self, order_admin, staff_user
    ):
        order = _delivered_order("100.00")

        with FakeStripeRefunds() as stripe_api:
            for amount in ("30.00", "70.00"):
                order_admin.refund_payment(
                    _post(staff_user, {"amount": amount, "reason": "RETURNED"}),
                    object_id=order.pk,
                )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        assert stripe_api.amounts == [3000, 7000]
        assert _refunds(order).count() == 2

    def test_more_than_is_left_is_refused_with_the_reason(
        self, order_admin, staff_user
    ):
        order = _delivered_order("100.00")
        request = _post(staff_user, {"amount": "100.01", "reason": "RETURNED"})

        with FakeStripeRefunds() as stripe_api:
            response = order_admin.refund_payment(request, object_id=order.pk)

        assert "HX-Redirect" in response.headers
        assert _messages(request) == [
            (
                "Refund amount (100.01) cannot exceed the refundable amount "
                "(100.00)."
            )
        ]
        assert stripe_api.calls == []
        assert not _refunds(order).exists()

    def test_an_order_no_provider_was_paid_through_is_not_offered_it(
        self, order_admin, staff_user
    ):
        """Nothing in the ledger can be refunded, so the action is not
        offered (the service still refuses with a reason, tested in
        ``test_refund_order_errors``)."""
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.DELIVERED,
            payment_status=PaymentStatus.COMPLETED,
            payment_id="OFFLINE_1",
            pay_way=None,
        )

        assert not order_admin.has_refund_permission(
            _post(staff_user, {}), object_id=order.pk
        )

    def test_a_refund_the_provider_declined_says_where_to_look(
        self, order_admin, staff_user
    ):
        order = _delivered_order("100.00")
        request = _post(staff_user, {"amount": "10.00", "reason": "RETURNED"})

        with FakeStripeRefunds(status="failed"):
            order_admin.refund_payment(request, object_id=order.pk)

        assert _messages(request) == [
            f"Order {order.pk} was not refunded; see the order history."
        ]
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert not _refunds(order).exists()
        # Nothing moved, so there is nothing staff are on record for.
        assert not LogEntry.objects.filter(object_id=str(order.pk)).exists()

    def test_a_refund_declined_part_way_says_how_much_moved(
        self, order_admin, staff_user
    ):
        """Paid twice, so the refund is split: the first payment's share
        goes through and the second is refused. Money moved, so it must not
        read as "was not refunded", and staff are on record for it."""
        order = _delivered_order("60.00")
        PaymentTransactionFactory(
            order=order,
            amount=Money(Decimal("40.00"), "EUR"),
            provider_reference="pi_second",
        )
        request = _post(staff_user, {"amount": "100.00", "reason": "RETURNED"})
        calls = {"n": 0}

        class _SecondPaymentRefused(FakeStripeRefunds):
            def _create(self, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise stripe.APIError("card_declined")
                return super()._create(**kwargs)

        with _SecondPaymentRefused():
            order_admin.refund_payment(request, object_id=order.pk)

        assert _messages(request) == [
            (
                f"Order {order.pk}: €60.00 of €100.00 refunded; the rest was "
                "declined: card_declined"
            )
        ]
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        [refund] = _refunds(order)
        assert refund.amount == Money(Decimal("60.00"), "EUR")
        entry = LogEntry.objects.get(object_id=str(order.pk))
        assert entry.user_id == staff_user.pk
        assert "60.00" in entry.change_message
        assert "100.00" in entry.change_message
        assert "Return" in entry.change_message

    @pytest.mark.parametrize(
        "data",
        [
            {"reason": "RETURNED"},
            {"amount": "10.00"},
            {"amount": "10.00", "reason": ""},
            {"amount": "0.00", "reason": "RETURNED"},
            {"amount": "-5.00", "reason": "RETURNED"},
        ],
        ids=[
            "no-amount",
            "no-reason",
            "blank-reason",
            "zero-amount",
            "negative-amount",
        ],
    )
    def test_an_incomplete_dialog_refunds_nothing(
        self, order_admin, staff_user, data
    ):
        """An empty or invalid dialog must not send money anywhere."""
        order = _delivered_order("100.00")

        with FakeStripeRefunds() as stripe_api:
            order_admin.refund_payment(
                _post(staff_user, data), object_id=order.pk
            )

        assert stripe_api.calls == []
        assert not _refunds(order).exists()


class TestTheDialogOffersTheRemainder:
    def test_the_amount_defaults_to_what_can_still_be_refunded(
        self, staff_user
    ):
        order = _delivered_order("100.00")
        PaymentTransactionFactory(
            order=order,
            charge=order.payment_transactions.get(),
            kind=PaymentTransactionKind.REFUND,
            amount=Money(Decimal("35.00"), "EUR"),
            provider_reference="re_earlier",
        )

        form = ReturnOrderForm(_post(staff_user, {}), order.pk)

        assert "65.00" in str(form.fields["amount"].help_text)

    def test_nothing_is_offered_for_an_order_with_no_recorded_payment(
        self, staff_user
    ):
        order = OrderFactory(num_order_items=0)

        form = ReturnOrderForm(_post(staff_user, {}), order.pk)

        assert form.fields["amount"].initial is None


class TestWhereTheActionIsOffered:
    """Wherever the ledger holds money that can still be refunded, whatever
    the order's status: a return, a goodwill refund, or a canceled order
    whose automatic refund was declined."""

    @pytest.mark.parametrize(
        "order_status",
        [
            OrderStatus.PENDING,
            OrderStatus.PROCESSING,
            OrderStatus.SHIPPED,
            OrderStatus.DELIVERED,
            OrderStatus.COMPLETED,
            OrderStatus.RETURNED,
            OrderStatus.CANCELED,
        ],
    )
    def test_it_is_offered_while_money_can_still_be_refunded(
        self, order_admin, staff_user, order_status
    ):
        order = _delivered_order(status=order_status)

        assert order_admin.has_refund_permission(
            _post(staff_user, {}), object_id=order.pk
        )

    def test_a_canceled_order_whose_refund_was_declined_can_be_refunded(
        self, order_admin, staff_user
    ):
        order = _delivered_order(status=OrderStatus.CANCELED)

        with FakeStripeRefunds() as stripe_api:
            request = _post(
                staff_user, {"amount": "100.00", "reason": "RETURNED"}
            )
            order_admin.refund_payment(request, object_id=order.pk)

        assert stripe_api.amounts == [10000]
        assert _status(order) == PaymentStatus.REFUNDED

    @pytest.mark.parametrize(
        "order_status", [OrderStatus.REFUNDED, OrderStatus.COMPLETED]
    )
    def test_it_is_not_offered_once_nothing_is_left(
        self, order_admin, staff_user, order_status
    ):
        order = _delivered_order(status=order_status)
        with FakeStripeRefunds():
            RefundService.refund_order(order)

        assert not order_admin.has_refund_permission(
            _post(staff_user, {}), object_id=order.pk
        )

    def test_a_forged_request_for_an_order_with_nothing_to_refund_is_refused(
        self, order_admin, staff_user
    ):
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.PROCESSING,
            pay_way=None,
            payment_id="",
        )

        with FakeStripeRefunds() as stripe_api, pytest.raises(PermissionDenied):
            order_admin.refund_payment(
                _post(staff_user, {"amount": "10.00", "reason": "RETURNED"}),
                object_id=order.pk,
            )

        assert stripe_api.calls == []


class TestTheOrderPage:
    """What staff see on the order's change page."""

    @pytest.fixture
    def client(self):
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True),
            backend="tenant.auth_backends.PlatformStaffBackend",
        )
        return client

    def _page(self, client, order) -> str:
        response = client.get(
            reverse("admin:order_order_change", args=[order.pk])
        )
        assert response.status_code == 200
        return response.content.decode()

    def test_the_ledger_is_listed_read_only(self, client):
        order = _delivered_order("100.00")
        PaymentTransactionFactory(
            order=order,
            charge=order.payment_transactions.get(),
            kind=PaymentTransactionKind.REFUND,
            amount=Money(Decimal("12.50"), "EUR"),
            provider_reference="re_on_the_page",
            description="Damaged in transit",
        )

        html = self._page(client, order)

        assert "re_on_the_page" in html
        assert "pi_admin" in html
        assert "Damaged in transit" in html
        # Append-only: no way to add, change or delete a row from here.
        assert "payment_transactions-TOTAL_FORMS" in html
        assert 'name="payment_transactions-0-amount"' not in html

    def test_the_refund_action_is_offered_for_a_delivered_order(self, client):
        order = _delivered_order("100.00", status=OrderStatus.DELIVERED)

        assert "refund_payment" in self._page(client, order)

    def test_it_is_not_offered_when_nothing_is_left_to_refund(self, client):
        order = _delivered_order("100.00", status=OrderStatus.DELIVERED)
        with FakeStripeRefunds():
            RefundService.refund_order(order)

        assert "refund_payment" not in self._page(client, order)


class TestTheDialogOffersTheValueOfWhatCanComeBack:
    """The amount is the value the customer returned: the card first, then
    the gift cards and points the order also paid with."""

    def _paid_with_a_gift_card(self):

        order = _delivered_order(
            "40.00", gift_card_amount=Money(Decimal("60.00"), "EUR")
        )
        card = GiftCardFactory(initial_value=Money(Decimal("60.00"), "EUR"))
        GiftCardTransaction.objects.create(
            gift_card=card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=Decimal("-60.00"),
            order=order,
        )
        return order, card

    def test_the_goodwill_amount_explains_the_card_and_the_stored_value(
        self, staff_user
    ):
        order, _card = self._paid_with_a_gift_card()

        form = ReturnOrderForm(_post(staff_user, {}), order.pk)

        help_text = str(form.fields["amount"].help_text)
        assert "€100.00" in help_text
        assert "through the payment provider" in help_text
        assert "€40.00" in help_text
        assert "€60.00" in help_text
        assert "gift cards" in help_text

    def test_an_order_with_no_stored_value_keeps_the_short_help(
        self, staff_user
    ):
        order = _delivered_order("100.00")

        form = ReturnOrderForm(_post(staff_user, {}), order.pk)

        assert str(form.fields["amount"].help_text) == (
            "For a refund that is no line of the order. Up to €100.00 can "
            "still be refunded."
        )

    def test_the_action_returns_the_value_and_says_how_much(
        self, order_admin, staff_user
    ):
        order, card = self._paid_with_a_gift_card()
        request = _post(staff_user, {"amount": "70.00", "reason": "RETURNED"})

        with FakeStripeRefunds() as stripe_api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert stripe_api.amounts == [4000]
        assert card.balance == Money(Decimal("30.00"), "EUR")
        assert _messages(request) == [f"Order {order.pk} refunded €70.00."]
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED


class TestRefundForAStatement:
    """The dialog's optional "For withdrawal statement": the refund pays the
    statement's units, which are then counted once."""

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
    def _form(staff_user, order, **data):
        data = {"_form_submitted": "true", "reason": "RETURNED", **data}
        return ReturnOrderForm(
            request=_post(staff_user, data), object_id=order.pk, data=data
        )

    def test_the_select_is_offered_for_an_accepted_statement_with_room(
        self, staff_user, order, first
    ):
        statement = accepted_statement(order, (first, 2))

        form = self._form(staff_user, order)

        assert [
            value for value, _label in form.fields["withdrawal"].choices
        ] == [
            "",
            NO_STATEMENT,
            str(statement.pk),
        ]
        # Never pre-selected: a wrong link would offer too many units.
        assert form.fields["withdrawal"].initial is None
        # Explicit while a statement is open: a statement or "not for one".
        assert form.fields["withdrawal"].required is True

    def test_there_is_no_select_without_a_statement(self, staff_user, order):
        assert "withdrawal" not in self._form(staff_user, order).fields

    def test_a_submitted_statement_is_not_offered(
        self, staff_user, order, first
    ):
        WithdrawalService.submit(
            order,
            key=uuid4(),
            full_name="Maria Papadopoulou",
            lines=[(first.pk, 1)],
        )

        assert "withdrawal" not in self._form(staff_user, order).fields

    def test_a_rejected_statement_is_not_offered(
        self, staff_user, order, first
    ):
        statement = accepted_statement(order, (first, 1))
        WithdrawalService.reject(statement, "Sent too late")

        assert "withdrawal" not in self._form(staff_user, order).fields

    def test_a_statement_with_no_room_left_is_not_offered(
        self, staff_user, order, first
    ):
        statement = accepted_statement(order, (first, 1))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(first, 1)], withdrawal=statement
            )

        assert "withdrawal" not in self._form(staff_user, order).fields

    def test_the_statement_of_another_order_is_not_offered(
        self, staff_user, order
    ):
        other = stripe_withdrawal_order(1)
        accepted_statement(other, (other.items.get(), 1))

        assert "withdrawal" not in self._form(staff_user, order).fields

    def test_choosing_it_links_the_refund_and_settles_the_statement(
        self, order_admin, staff_user, order, first
    ):
        statement = accepted_statement(order, (first, 2))
        request = _post(
            staff_user,
            {
                f"quantity_{first.pk}": "2",
                "reason": "RETURNED",
                "withdrawal": statement.pk,
            },
        )

        with FakeStripeRefunds() as stripe_api:
            response = order_admin.refund_payment(request, object_id=order.pk)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:order_order_change", args=[order.pk]
        )
        assert stripe_api.amounts == [2000]
        [attempt] = RefundAttempt.objects.filter(order=order)
        assert attempt.withdrawal_id == statement.pk
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        assert _messages(request)[-1] == (
            "The withdrawal statement is marked as refunded."
        )
        entry = LogEntry.objects.get(object_id=str(order.pk))
        assert entry.change_message.endswith(
            f"(withdrawal statement {statement.pk})"
        )

    def test_it_quotes_what_the_statement_is_still_owed(
        self, staff_user, order, first
    ):
        """A refund for the statement of 20.00 that gave 15.00 back later
        paid half of its first unit. For no statement, a unit is worth all
        of its 10.00."""
        statement = accepted_statement(order, (first, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(first, 2)], withdrawal=statement
            )
        refund = order.payment_transactions.get(
            kind=PaymentTransactionKind.REFUND
        )
        RefundBooking.book_refund_reversal(
            order,
            charge=refund.charge,
            amount=Money("15.00", "EUR"),
            reference=refund.provider_reference,
        )
        WithdrawalService.recheck_statements(order.pk)

        quotes = []
        for choice in (statement.pk, NO_STATEMENT):
            form = self._form(
                staff_user,
                order,
                **{
                    f"quantity_{first.pk}": "1",
                    "reason": "RETURNED",
                    "withdrawal": choice,
                },
            )
            assert form.is_valid(), form.errors
            quotes.append(form.requested_amount())

        assert quotes == [Decimal("5.00"), Decimal("10.00")]

    def test_not_for_a_statement_leaves_it_alone(
        self, order_admin, staff_user, order, first
    ):
        statement = accepted_statement(order, (first, 2))
        request = _post(
            staff_user,
            {
                f"quantity_{first.pk}": "2",
                "reason": "RETURNED",
                "withdrawal": NO_STATEMENT,
            },
        )

        with FakeStripeRefunds():
            order_admin.refund_payment(request, object_id=order.pk)

        [attempt] = RefundAttempt.objects.filter(order=order)
        assert attempt.withdrawal_id is None
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.ACCEPTED

    def test_with_an_open_statement_the_choice_is_required(
        self, staff_user, order, first
    ):
        # Left unlinked by mistake, a refund made for the statement would
        # count beside it and the statement could never be settled.
        accepted_statement(order, (first, 2))
        form = self._form(
            staff_user,
            order,
            **{f"quantity_{first.pk}": "2", "reason": "RETURNED"},
        )

        assert not form.is_valid()
        assert "withdrawal" in form.errors

    def test_the_restock_option_is_recorded_on_the_statement(
        self, order_admin, staff_user, order, first
    ):
        statement = accepted_statement(order, (first, 2))
        request = _post(
            staff_user,
            {
                f"quantity_{first.pk}": "2",
                "reason": "RETURNED",
                "restock": "on",
                "withdrawal": statement.pk,
            },
        )

        with FakeStripeRefunds():
            order_admin.refund_payment(request, object_id=order.pk)

        assert statement.items.get().restocked == 2

    def test_a_refund_made_for_free_lines_still_records_the_restock(
        self, order_admin, staff_user, order, first
    ):
        """Lines worth nothing move no money, only the shelf; with a
        statement the shelf is recorded on it, and the statement, which
        needs no money, is settled."""
        statement = accepted_statement(order, (first, 1))
        OrderItem.objects.filter(pk=first.pk).update(price=Money("0.00", "EUR"))
        request = _post(
            staff_user,
            {
                f"quantity_{first.pk}": "1",
                "reason": "RETURNED",
                "restock": "on",
                "withdrawal": statement.pk,
            },
        )

        with FakeStripeRefunds() as stripe_api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert stripe_api.calls == []
        assert statement.items.get().restocked == 1
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED


class TestARefundForAStatementIsRefusedByTheForm:
    """Each refusal ``refund_order`` makes for a statement is said by the
    form first, before anything is sent."""

    @pytest.fixture
    def order(self):
        return delivered_to_the_customer(stripe_withdrawal_order(3, 2))

    @pytest.fixture
    def first(self, order):
        return order.items.order_by("pk")[0]

    @pytest.fixture
    def second(self, order):
        return order.items.order_by("pk")[1]

    @pytest.fixture
    def statement(self, order, first):
        return accepted_statement(order, (first, 2))

    @staticmethod
    def _form(staff_user, order, statement, **data):
        data = {
            "_form_submitted": "true",
            "reason": "RETURNED",
            "withdrawal": statement.pk,
            **data,
        }
        return ReturnOrderForm(
            request=_post(staff_user, data), object_id=order.pk, data=data
        )

    def test_a_line_that_is_not_on_the_statement(
        self, staff_user, order, statement, second
    ):
        form = self._form(
            staff_user, order, statement, **{f"quantity_{second.pk}": "1"}
        )

        assert not form.is_valid()
        assert form.errors == {
            f"quantity_{second.pk}": [
                "A line to refund is not on the withdrawal statement."
            ]
        }

    def test_more_units_than_the_statement_has_left(
        self, staff_user, order, statement, first
    ):
        form = self._form(
            staff_user, order, statement, **{f"quantity_{first.pk}": "3"}
        )

        assert not form.is_valid()
        assert form.errors == {
            f"quantity_{first.pk}": [
                (
                    "The withdrawal statement has only 2 unit(s) of a line "
                    "left to refund, and 3 were asked."
                )
            ]
        }

    def test_the_units_an_earlier_refund_for_it_took(
        self, staff_user, order, statement, first
    ):
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(first, 1)], withdrawal=statement
            )

        form = self._form(
            staff_user, order, statement, **{f"quantity_{first.pk}": "2"}
        )

        assert not form.is_valid()
        assert "only 1 unit(s)" in form.errors[f"quantity_{first.pk}"][0]

    def test_a_goodwill_amount(self, staff_user, order, statement):
        form = self._form(staff_user, order, statement, amount="5.00")

        assert not form.is_valid()
        assert form.non_field_errors() == [
            (
                "A refund for a withdrawal statement is made by its lines: "
                "choose the units to refund."
            )
        ]

    def test_the_shipping_alone(self, staff_user, order, statement):
        Order.objects.filter(pk=order.pk).update(
            shipping_price=Money("5.00", "EUR")
        )

        form = self._form(staff_user, order, statement, include_shipping="on")

        assert not form.is_valid()
        assert form.non_field_errors() == [
            (
                "A refund for a withdrawal statement is made by its lines: "
                "choose the units to refund."
            )
        ]

    def test_a_retry(self, staff_user, order, statement, first):
        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(order, lines=[(first, 1)])

        form = self._form(staff_user, order, statement, retry_pending="on")

        assert not form.is_valid()
        assert form.non_field_errors() == [
            (
                "A retry repeats the refund it names, statement included: "
                "give no withdrawal statement with it."
            )
        ]

    def test_a_restock_past_what_the_statement_has_left(
        self, staff_user, order, statement, first
    ):
        WithdrawalService.record_restock(order, statement.pk, {first.pk: 1})

        form = self._form(
            staff_user,
            order,
            statement,
            restock="on",
            **{f"quantity_{first.pk}": "2"},
        )

        assert not form.is_valid()
        assert form.errors == {
            "restock": [
                (
                    "The statement has only 1 unit(s) of this line left to "
                    "restock."
                )
            ]
        }

    def test_a_statement_that_is_no_longer_offered(
        self, staff_user, order, first, second
    ):
        """A statement rejected since the dialog opened is an invalid
        choice, not a link to a statement that no longer stands."""
        rejected = accepted_statement(order, (first, 1))
        accepted_statement(order, (second, 1))
        WithdrawalService.reject(rejected, "Sent too late")

        form = self._form(
            staff_user, order, rejected, **{f"quantity_{first.pk}": "1"}
        )

        assert not form.is_valid()
        assert list(form.errors) == ["withdrawal"]
