"""A credit and the cancel of its receipt never both reach AADE, and two staff
who press "Issue receipt" at once get one receipt. On two real connections."""

from __future__ import annotations

import threading
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import transaction
from django.utils import timezone

from order.accounting import invoicing, open_cancel, receipt_render
from order.accounting.credit_documents import create_pending_credits
from order.accounting.invoicing import generate_invoice
from order.accounting.mydata import service
from order.models import Invoice, Order
from order.models.invoice import InvoiceCounter, MyDataStatus
from order.refunds.service import RefundService
from order.tasks import receipts
from order.tasks.mydata import (
    send_credit_to_mydata,
)
from order.tasks.receipts import (
    generate_order_invoice,
    issue_receipt_for_staff,
)
from tests.utils.concurrency import Worker, in_thread, race
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    cancel_receipt_of,
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.assert_english,
    pytest.mark.usefixtures("no_weasyprint"),
]

WAIT = 20


@pytest.fixture
def aade():
    with (
        mydata_enabled(auto_submit=False),
        FakeAade() as fake,
        FakeStripeRefunds(),
    ):
        yield fake


@pytest.fixture
def unsent(aade):
    """A receipt in force, and the credit of a refund that waits to be sent."""
    order = paid_receipt_order()
    invoice = registered_receipt_of(order)
    RefundService.refund_order(order, amount=eur("30.00"))
    [credit_id] = create_pending_credits(order.pk)
    return order, invoice, credit_id


def test_c7_the_cancel_comes_first(aade, unsent):
    """The credit's send found no cancel, and then one was written. It judges
    again under the order's row, which it waits for."""
    order, invoice, credit_id = unsent
    judged, go_on = threading.Event(), threading.Event()
    failures: list[BaseException] = []
    sent: list[bool] = []
    waited: list[bool] = []
    judge = open_cancel.in_force_of

    def look_up(*_args, **_kwargs) -> None:
        judged.set()
        assert go_on.wait(WAIT)

    with patch.object(service, "look_up_before_sending", side_effect=look_up):
        sender = in_thread(
            lambda: sent.append(send_credit_to_mydata(credit_id)), failures
        )
        assert judged.wait(WAIT), failures

        def judge_as_the_send_goes_on(receipt):
            if not go_on.is_set():
                go_on.set()
                waited.append(sender.blocked_within(WAIT))
            return judge(receipt)

        with patch.object(
            open_cancel, "in_force_of", side_effect=judge_as_the_send_goes_on
        ):
            canceled = cancel_receipt_of(order)
        sender.finish(WAIT)

    assert failures == []
    assert (waited, canceled, sent) == ([True], True, [False])
    assert (aade.cancelled, aade.credits) == ([invoice.mydata_mark], [])


def test_c7_the_credit_comes_first(aade, unsent):
    """The cancel starts while the credit is at AADE: no row is locked there,
    so it reads that the credit was sent, and is refused at once."""
    order, _invoice, credit_id = unsent
    at_aade, answer = threading.Event(), threading.Event()
    failures: list[BaseException] = []
    sent: list[bool] = []
    send = aade._send

    def slow(xml_bytes: bytes) -> bytes:
        at_aade.set()
        assert answer.wait(WAIT)
        return send(xml_bytes)

    with patch(
        "order.accounting.mydata.client.MyDataClient.send_invoices",
        side_effect=slow,
    ):
        sender = in_thread(
            lambda: sent.append(send_credit_to_mydata(credit_id)), failures
        )
        assert at_aade.wait(WAIT), failures
        canceled = cancel_receipt_of(order)
        answer.set()
        sender.finish(WAIT)

    assert failures == []
    assert (canceled, sent) == (False, [True])
    assert (aade.cancelled, len(aade.credits)) == ([], 1)
    assert credits_of(order).get().mydata_status == MyDataStatus.CONFIRMED


@pytest.fixture
def canceled(aade):
    """A shipped order whose receipt staff canceled in myDATA."""
    order = paid_receipt_order()
    registered_receipt_of(order)
    assert cancel_receipt_of(order) is True
    return order


def _receipts(order: Order) -> list[tuple[Decimal, bool, str]]:
    return [
        (row.total.amount, row.superseded_at is None, row.mydata_status)
        for row in Invoice.objects.filter(order=order).order_by("pk")
    ]


CANCELED = (Decimal("100.00"), False, MyDataStatus.CANCELED)


def test_i15_the_second_press_waits_and_finds_the_first_ones_work(canceled):
    """What each press asks for runs after both, once each."""
    failures: list[BaseException] = []
    said: list[str | None] = []
    waited: list[bool] = []
    asked: list[int] = []
    second: list[Worker] = []
    set_aside = receipts._set_aside

    def press() -> None:
        said.append(issue_receipt_for_staff(canceled))

    def set_aside_as_another_presses(*args) -> None:
        second.append(in_thread(press, failures))
        waited.append(second[0].blocked_within(WAIT))
        set_aside(*args)

    with (
        patch.object(
            receipts, "_set_aside", side_effect=set_aside_as_another_presses
        ) as replaced,
        patch.object(
            receipts.tenant_celery,
            "dispatch_on_commit",
            side_effect=lambda _task, args: asked.extend(args),
        ),
    ):
        press()
        second[0].finish(WAIT)

    assert (failures, waited, said) == ([], [True], [None, None])
    replaced.assert_called_once()
    number = InvoiceCounter.objects.get().next_number
    assert asked == [canceled.pk, canceled.pk]
    for order_id in asked:
        assert generate_order_invoice(order_id) is True
    assert _receipts(canceled) == [
        CANCELED,
        (Decimal("100.00"), True, MyDataStatus.CONFIRMED),
    ]
    assert InvoiceCounter.objects.get().next_number == number + 1


def test_i15_two_that_issue_at_once_make_one_and_render_it_once(canceled):
    """The second looked before the first wrote its row."""
    Invoice.objects.filter(order=canceled).update(superseded_at=timezone.now())
    number = InvoiceCounter.objects.get().next_number
    both_looked = threading.Barrier(2)
    persist = invoicing._persist_invoice_row

    def once_both_looked(*args, **kwargs):
        both_looked.wait(WAIT)
        return persist(*args, **kwargs)

    with (
        patch.object(
            invoicing, "_persist_invoice_row", side_effect=once_both_looked
        ),
        patch.object(
            receipt_render, "render_pdf_bytes", return_value=b"%PDF-1.4 test"
        ) as rendered,
    ):
        issued, failures = race(lambda: generate_invoice(canceled))

    assert failures == []
    assert issued[0] == issued[1]
    assert _receipts(canceled) == [
        CANCELED,
        (Decimal("100.00"), True, MyDataStatus.NOT_SENT),
    ]
    assert InvoiceCounter.objects.get().next_number == number + 1
    rendered.assert_called_once()


def test_the_last_failure_waits_for_a_receipt_being_issued(aade):
    order = paid_receipt_order()
    mark_shipped(order)
    failures: list[BaseException] = []

    def fail():
        with pytest.raises(RuntimeError, match="^counter failed$"):
            generate_order_invoice.apply(
                args=[order.pk],
                retries=generate_order_invoice.max_retries,
                throw=True,
            )

    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        with patch.object(
            receipts,
            "generate_invoice",
            side_effect=RuntimeError("counter failed"),
        ):
            worker = in_thread(fail, failures)
            waited = worker.blocked_within(WAIT)
        issued = generate_invoice(locked)
    worker.finish(WAIT)
    assert (failures, waited) == ([], True)
    order.refresh_from_db()
    assert order.invoice == issued
    assert "receipt_failed" not in order.metadata
