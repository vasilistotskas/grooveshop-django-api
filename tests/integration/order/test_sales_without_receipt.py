"""The sales that stand and have no receipt in force (#1513): the dashboard's
line, the order list's filter and "Issue receipt" ask one rule
(``receipt_rules.sales_without_receipt``), ``docs/order/fiscal-receipt-canceled.md``
("Which orders are on staff's list"). The sales that were put back are in
``test_kept_goods_documents.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django_celery_results.models import TaskResult

from admin.dashboard.store import queries
from order.accounting.receipt_rules import (
    receipt_issuable,
    sales_without_receipt,
)
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.service import OrderLifecycleService
from order.models import Invoice, Order
from order.models.invoice import MyDataStatus
from order.models.return_receipt import ReturnReceipt
from order.refunds.service import RefundService
from order.tasks.mydata import cancel_mydata_credit
from order.tasks.periodic import allocate_credit_sources
from order.tasks.receipts import generate_order_invoice, issue_receipt_for_staff
from shipping_acs.enum import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.dispatch import assert_published_once, trace_attempt
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    cancel_receipt_of,
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.receipt_movement import acs_order, issue_receipt_of, paid_order
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("no_weasyprint"),
]


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake, FakeStripeRefunds():
        yield fake


def _registered(*, paid_online: bool = True) -> Order:
    order = (
        paid_receipt_order(payment_id=f"pi_{uuid4()}")
        if paid_online
        else paid_receipt_order(paid_online=False)
    )
    registered_receipt_of(order)
    return Order.objects.get(pk=order.pk)


def _canceled(status: str = OrderStatus.DELIVERED) -> Order:
    """A sale of 100 whose receipt staff canceled in myDATA."""
    order = _registered()
    assert cancel_receipt_of(order) is True
    Order.objects.filter(pk=order.pk).update(status=status)
    return Order.objects.get(pk=order.pk)


def _refunded(amount: str | None, *, credit_canceled: bool) -> Order:
    """The same, *amount* of it (``None``: all) paid back before the cancel,
    as a receipt canceled before #1507 may have left its credit."""
    order = _registered()
    RefundService.refund_order(order, amount=eur(amount) if amount else None)
    if credit_canceled:
        assert cancel_mydata_credit(credits_of(order).get().pk) is True
    Invoice.objects.filter(order=order).update(
        mydata_status=MyDataStatus.CANCELED
    )
    return Order.objects.get(pk=order.pk)


def _came_back_unpaid() -> Order:
    order = _registered(paid_online=False)
    OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
    assert cancel_mydata_credit(credits_of(order).get().pk) is True
    assert cancel_receipt_of(order) is True
    return Order.objects.get(pk=order.pk)


def _with_its_return_receipt() -> Order:
    order = _canceled(OrderStatus.RETURNED)
    ReturnReceipt.objects.create(
        order=order,
        invoice=order.invoice,
        return_number="RET-2027-000001",
        mydata_status=MyDataStatus.CONFIRMED,
        mydata_mark=400000000001103,
    )
    return order


def _with_a_cancel_unanswered() -> Order:
    order = _registered()
    Invoice.objects.update(mydata_cancel_unanswered_at=timezone.now())
    return order


def _issued_again() -> Order:
    order = _canceled()
    assert issue_receipt_for_staff(order) is None
    invoice = Invoice.objects.of(order)
    assert invoice is not None
    assert invoice.mydata_status == MyDataStatus.CONFIRMED
    return order


def _with_an_invoice() -> Order:
    order = _canceled()
    Order.objects.filter(pk=order.pk).update(
        document_type=OrderDocumentTypeEnum.INVOICE
    )
    return order


#: The order, and whether it is on the list.
CASES: dict[str, tuple[Callable[[], Order], bool]] = {
    "shipped": (lambda: _canceled(OrderStatus.SHIPPED), True),
    "delivered": (_canceled, True),
    "completed": (lambda: _canceled(OrderStatus.COMPLETED), True),
    "returned": (lambda: _canceled(OrderStatus.RETURNED), True),
    "refunded in part": (
        lambda: _refunded("30.00", credit_canceled=True),
        True,
    ),
    "refunded in part, its credit in force": (
        lambda: _refunded("30.00", credit_canceled=False),
        False,
    ),
    "refunded in full": (lambda: _refunded(None, credit_canceled=True), False),
    "closed unpaid": (_came_back_unpaid, False),
    "its return receipt in force": (_with_its_return_receipt, False),
    "canceled": (lambda: _canceled(OrderStatus.CANCELED), False),
    "refunded, by its status": (
        lambda: _canceled(OrderStatus.REFUNDED),
        False,
    ),
    "its receipt stands": (_registered, False),
    "a cancel of it has no answer": (_with_a_cancel_unanswered, False),
    "issued again": (_issued_again, False),
    "an invoice order": (_with_an_invoice, False),
}


def _listed() -> list[int]:
    return list(sales_without_receipt().values_list("pk", flat=True))


@pytest.mark.parametrize("case", CASES)
def test_the_list_holds_what_the_button_issues(aade, case):
    make, owed = CASES[case]
    order = make()

    assert _listed() == ([order.pk] if owed else [])

    assert (issue_receipt_for_staff(order) is None) is owed
    assert _listed() == []


def test_one_whose_credit_is_canceled_since_comes_to_the_list(aade):
    order = _refunded("30.00", credit_canceled=False)
    assert _listed() == []

    assert cancel_mydata_credit(credits_of(order).get().pk) is True

    assert _listed() == [order.pk]


@pytest.mark.usefixtures("dispatch_point")
def test_listed_before_and_after_the_pickup(
    aade, django_capture_on_commit_callbacks
):
    """L8 then L2."""
    order = acs_order()
    issue_receipt_of(order, django_capture_on_commit_callbacks)
    assert cancel_receipt_of(order) is True
    order.refresh_from_db()
    assert order.status == OrderStatus.PROCESSING
    assert _listed() == [order.pk]

    OrderLifecycleService.update_order_status(order, OrderStatus.SHIPPED)

    assert _listed() == [order.pk]


def _before_pickup(carrier: str) -> Order:
    if carrier == "acs":
        order = acs_order()
    else:
        order = paid_order("boxnow")
        BoxNowShipmentFactory(order=order, with_parcel=True)
    Invoice.objects.create(
        order=order,
        invoice_number=f"INV-2026-{order.pk:06d}",
        mydata_status=MyDataStatus.CANCELED,
    )
    return order


@pytest.mark.usefixtures("dispatch_point")
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_only_while_the_voucher_is_live(aade, carrier):
    order = _before_pickup(carrier)
    assert receipt_issuable(order)
    assert _listed() == [order.pk]

    if carrier == "acs":
        shipment = AcsShipment.objects.get(order=order)
        shipment.shipment_state = AcsShipmentState.CANCELED
        shipment.save()
    else:
        shipment = BoxNowShipment.objects.get(order=order)
        shipment.parcel_state = BoxNowParcelState.CANCELED
        shipment.save()

    assert not receipt_issuable(order)
    assert _listed() == []


@pytest.mark.usefixtures("dispatch_point")
def test_as_many_queries_for_one_waiting_parcel_as_for_a_hundred(aade):
    def queries_for(orders):
        with CaptureQueriesContext(connection) as asked:
            assert sorted(_listed()) == [order.pk for order in orders]
        return len(asked)

    orders = [_before_pickup("acs")]
    one = queries_for(orders)
    orders.extend(
        _before_pickup("boxnow" if i % 2 else "acs") for i in range(99)
    )
    assert queries_for(orders) == one


def test_one_that_waits_for_its_refund_is_on_the_list_of_those(aade):
    order = _canceled()
    with patch(
        "order.tasks.receipts.receipt_blockers", return_value="a refund"
    ):
        assert "is deferred" in issue_receipt_for_staff(order)

    assert _listed() == []
    assert [o.pk for o in Order.objects.receipt_deferred()] == [order.pk]


def _failing():
    return patch(
        "order.accounting.invoicing.InvoiceCounter.allocate",
        side_effect=RuntimeError("the counter is locked"),
    )


def _first_receipt():
    order = paid_receipt_order()
    mark_shipped(order)
    return order


def _last_try(order):
    return generate_order_invoice.apply(
        args=[order.pk], retries=generate_order_invoice.max_retries, throw=True
    )


def test_only_the_last_failure_is_stored_and_listed_until_issue(aade):
    order = _first_receipt()
    before = order.metadata.copy()
    task = generate_order_invoice
    with _failing(), patch.object(task, "apply_async") as publish:
        trace_attempt(connection, task, [order.pk], retries=0)
        publish.assert_called_once()
        assert TaskResult.objects.get(task_id="attempt-id").status == "RETRY"
        order.refresh_from_db()
        assert order.metadata == before
        assert _listed() == []

        trace_attempt(connection, task, [order.pk], retries=task.max_retries)
        publish.assert_called_once()

    assert TaskResult.objects.get(task_id="attempt-id").status == "FAILURE"
    order.refresh_from_db()
    assert order.metadata == {**before, "receipt_failed": True}
    assert not Order.objects.receipt_deferred().exists()
    assert _listed() == [order.pk]
    assert issue_receipt_for_staff(order) is None
    order.refresh_from_db()
    assert order.invoice.mydata_status == MyDataStatus.CONFIRMED
    assert "receipt_failed" not in order.metadata
    assert _listed() == []


@pytest.mark.parametrize("end", ["canceled", "refunded"])
def test_a_failed_first_receipt_leaves_the_list_when_the_sale_ends(aade, end):
    order = _first_receipt()
    with (
        _failing(),
        pytest.raises(RuntimeError, match="^the counter is locked$"),
    ):
        _last_try(order)
    assert _listed() == [order.pk]

    if end == "canceled":
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.CANCELED)
    else:
        RefundService.refund_order(order)
    assert Invoice.objects.of(order) is None
    assert _listed() == []


def test_nothing_waits_for_the_receipt_of_a_payment_a_cent_short(aade):
    """Refunded in full, the store kept nothing of it: the order is on neither
    list, the button says why, and no task asks for the receipt again."""
    order = _first_receipt()
    order.payment_transactions.update(amount=eur("99.99"))
    with (
        _failing(),
        pytest.raises(RuntimeError, match="^the counter is locked$"),
    ):
        _last_try(order)
    assert _listed() == [order.pk]

    RefundService.refund_order(order)

    assert _listed() == []
    assert not Order.objects.receipt_deferred().exists()
    assert issue_receipt_for_staff(order) == (
        f"Order #{order.pk} was refunded in full before its receipt was "
        "issued, so there is no sale to document."
    )
    allocate_credit_sources()
    assert Invoice.objects.of(order) is None


def test_a_part_payment_given_back_leaves_the_sale_waiting(aade):
    """60.00 of 100.00 never settled the order: its price is what has to go
    back, so staff still find it and the button issues the receipt."""
    order = _first_receipt()
    order.payment_transactions.update(amount=eur("60.00"))
    with (
        _failing(),
        pytest.raises(RuntimeError, match="^the counter is locked$"),
    ):
        _last_try(order)

    RefundService.refund_order(order)

    assert _listed() == [order.pk]
    assert issue_receipt_for_staff(order) is None
    assert Invoice.objects.get(order=order).total.amount == Decimal("40.00")
    assert _listed() == []


def _fail_reading(order):
    with (
        patch.object(
            Order.objects,
            "select_related",
            side_effect=RuntimeError("read failed"),
        ),
        pytest.raises(RuntimeError, match="^read failed$"),
    ):
        _last_try(order)
    order.refresh_from_db()
    assert order.metadata["receipt_failed"] is True


def test_the_last_try_fails_while_reading_the_order(aade):
    order = _first_receipt()
    _fail_reading(order)
    assert _listed() == [order.pk]


def test_a_failed_copy_does_not_end_the_wait_for_a_refund(aade):
    order = _first_receipt()
    with patch(
        "order.tasks.receipts.receipt_blockers", return_value="a refund"
    ):
        assert "is deferred" in issue_receipt_for_staff(order)
    _fail_reading(order)
    assert list(Order.objects.receipt_deferred()) == [order]
    assert _listed() == []

    allocate_credit_sources()
    order.refresh_from_db()
    assert order.invoice.mydata_status == MyDataStatus.CONFIRMED
    assert "receipt_failed" not in order.metadata
    assert "receipt_deferred" not in order.metadata


def test_a_retry_the_broker_refuses_is_a_final_failure(aade):
    order = _first_receipt()
    task = generate_order_invoice
    with (
        _failing(),
        patch.object(
            task, "apply_async", side_effect=OSError("publish failed")
        ),
    ):
        trace_attempt(connection, task, [order.pk], retries=0)
    assert TaskResult.objects.get(task_id="attempt-id").status == "FAILURE"
    assert _listed() == [order.pk]


def test_a_failure_to_mark_the_order_reaches_the_worker(aade):
    order = _first_receipt()
    with (
        _failing(),
        patch.object(Order, "save", side_effect=RuntimeError("mark failed")),
        pytest.raises(RuntimeError, match="^mark failed$") as caught,
    ):
        _last_try(order)
    assert str(caught.value.__context__) == "the counter is locked"


def test_the_row_clears_the_mark_even_if_the_pdf_fails(aade):
    order = _first_receipt()
    with (
        _failing(),
        pytest.raises(RuntimeError, match="^the counter is locked$"),
    ):
        _last_try(order)
    assert _listed() == [order.pk]
    with (
        patch(
            "order.accounting.receipt_render.render_pdf_bytes",
            side_effect=RuntimeError("PDF failed"),
        ),
        pytest.raises(RuntimeError, match="^PDF failed$"),
    ):
        _last_try(order)
    order.refresh_from_db()
    assert order.invoice.has_document() is False
    assert "receipt_failed" not in order.metadata
    assert _listed() == []


class TestTheNextReceiptIsNotIssued:
    """Staff pressed, the old receipt is set aside, and the task that issues
    the next one failed for good."""

    @staticmethod
    def _fail_after_commit(order, publish):
        # The worker runs after the transaction setting the old one aside.
        assert_published_once(publish, [order.pk])
        with (
            _failing(),
            pytest.raises(RuntimeError, match="^the counter is locked$"),
        ):
            _last_try(order)

    def test_the_order_stays_on_the_list_until_it_is(self, aade):
        order = _canceled()
        with patch.object(generate_order_invoice, "apply_async") as publish:
            assert issue_receipt_for_staff(order) is None
        self._fail_after_commit(order, publish)
        assert Invoice.objects.of(order) is None
        assert _listed() == [order.pk]

        assert issue_receipt_for_staff(order) is None

        invoice = Invoice.objects.of(order)
        assert invoice is not None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert _listed() == []

    def test_nor_one_that_had_waited_for_its_refund(self, aade):
        order = _canceled()
        with patch(
            "order.tasks.receipts.receipt_blockers", return_value="a refund"
        ):
            assert "is deferred" in issue_receipt_for_staff(order)
        assert _listed() == []

        with patch.object(generate_order_invoice, "apply_async") as publish:
            allocate_credit_sources()
        self._fail_after_commit(order, publish)

        assert not Order.objects.receipt_deferred().exists()
        assert _listed() == [order.pk]


def test_a_store_that_issues_outside_the_platform_has_none(aade):
    order = _canceled()
    assert _listed() == [order.pk]

    with mydata_enabled(ready=False):
        assert _listed() == []
        assert "outside the platform" in issue_receipt_for_staff(order)


class TestWhatItCosts:
    def _queries(self) -> int:
        with CaptureQueriesContext(connection) as asked:
            sales_without_receipt()
        return len(asked)

    def test_as_many_queries_for_one_as_for_three(self, aade):
        """Whatever becomes of each: listed, or refused."""

        def one_more() -> int:
            _canceled()
            _refunded("30.00", credit_canceled=True)
            _refunded(None, credit_canceled=True)
            return self._queries()

        assert one_more() == one_more() == one_more()

    def test_the_settings_are_read_only_for_a_candidate(self, aade):
        _registered()
        _canceled(OrderStatus.CANCELED)
        _came_back_unpaid()

        with patch(
            "order.accounting.receipt_rules.mydata_config.load_config"
        ) as settings:
            assert self._queries() == 1

        settings.assert_not_called()


def test_staff_find_it_from_the_dashboard(aade):
    order = _canceled()
    _registered()
    client = Client()
    client.force_login(
        UserAccountFactory(is_staff=True, is_superuser=True),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )

    def found() -> tuple[int, list[int]]:
        page = client.get(
            reverse("admin:order_order_changelist"), {"books": "no_receipt"}
        )
        return (
            queries.attention_counts.compute()["sales_without_receipt"],
            [o.pk for o in page.context["cl"].result_list],
        )

    assert found() == (1, [order.pk])

    generate_order_invoice(order.pk)
    assert found() == (1, [order.pk])

    assert issue_receipt_for_staff(order) is None
    assert found() == (0, [])
    assert order.payment_status == PaymentStatus.COMPLETED
