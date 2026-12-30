"""Nothing acts on a myDATA document while a cancel of it is open.

``docs/order/fiscal-mydata.md`` ("Who asks before acting") lists every place that
acts on one, or judges by its state. These tests walk that list: the code has no
place that is not on it, and none that must ask acts while the answer is out.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from order.accounting.credit_documents import create_pending_credits
from order.accounting.mydata.exceptions import MyDataTransportError
from order.accounting.return_documents import create_return_receipt
from order.admin.order import OrderAdmin
from order.communications.send_again import emails_due
from order.enum.status import OrderStatus
from order.lifecycle import kept_goods
from order.models import Invoice, Order, RetailCredit, ReturnReceipt
from order.models.invoice import MyDataStatus
from order.refunds.service import RefundService
from order.serializers.order_detail import OrderDetailSerializer
from order.tasks.credit_receipts import send_credit_email
from order.tasks.mydata import (
    cancel_mydata_invoice,
    decide_unanswered_cancel,
    retry_receipts_with_mydata,
    send_credit_to_mydata,
)
from order.tasks.receipts import send_invoice_email
from order.tasks.returns import (
    cancel_mydata_return,
    close_returned_movement,
    issue_return_receipt,
    send_return_receipt_to_mydata,
)
from tests.integration.order.test_kept_goods_documents import _closed
from tests.integration.order.test_receipt_with_movement_cancel import (
    _admin_request,
)
from tests.integration.order.test_return_receipt import _shipped_acs
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    cancel_receipt_of,
    credits_of,
    eur,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.receipt_movement import emailed, order_notes
from tests.utils.sql_locks import locked_tables
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("no_weasyprint"),
]

REPO_ROOT = Path(__file__).resolve().parents[3]

#: What acts on a document: AADE is called, a row is closed, the customer
#: gets it.
_ACTS = {
    "cancel_document",
    "confirm_delivery_return",
    "decide_cancel",
    "is_deliverable",
    "persist_withdrawn",
    "registered_credits",
    "send_document_email",
    "submit_document",
}
#: What a place that judges by a document's state names.
_STATE = {
    "MyDataStatus",
    "mydata_mark",
    "mydata_mark__isnull",
    "superseded_at",
}
_DOCUMENTS = {"Invoice", "RetailCredit", "ReturnReceipt"}
#: They define, transport or show the state (the page says so below its tables).
_ONLY_SHOW_IT = (
    "admin/dashboard/",
    "order/accounting/mydata/",
    "order/emails/",
    "order/models/",
    "order/reporting/",
)
#: The question, and the two readers that carry it.
_QUESTION = {"why_wait", "is_deliverable", "registered_credits"}


def _creates(node: ast.AST) -> bool:
    match node:
        case ast.Call(func=ast.Name(id=name)):
            return name in _DOCUMENTS
        case ast.Call(func=ast.Attribute(attr="create") as made):
            return ast.unparse(made).split(".")[0] in _DOCUMENTS
    return False


def _names(node: ast.AST) -> set[str]:
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return {name}
        case ast.keyword(arg=str(name)):
            return {name}
    return set()


def _places() -> dict[str, set[str]]:
    """``module.function`` to the names it uses, for each function that acts on
    a document or judges by its state."""
    places: dict[str, set[str]] = {}

    def visit(node: ast.AST, module: str, inside: str, wanted: set[str]):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.ClassDef):
                visit(child, module, child.name, wanted)
                continue
            if inside and (_names(child) & wanted or _creates(child)):
                places.setdefault(f"{module}.{inside}", set())
            visit(child, module, inside, wanted)

    source = REPO_ROOT / "src"
    trees = {}
    for path in source.rglob("*.py"):
        name = path.relative_to(source).as_posix()
        if "/migrations/" in name or name.startswith(_ONLY_SHOW_IT):
            continue
        trees[path] = ast.parse(path.read_text())
        # A page of the admin shows the state; what it does it queues.
        own = _ACTS if name.startswith("order/admin/") else _ACTS | _STATE
        visit(trees[path], path.stem, "", own)
    for path, tree in trees.items():
        for function in ast.walk(tree):
            if (
                isinstance(function, ast.FunctionDef)
                and f"{path.stem}.{function.name}" in places
            ):
                places[f"{path.stem}.{function.name}"] |= {
                    name for node in ast.walk(function) for name in _names(node)
                }
    return places


def _tables() -> tuple[set[str], set[str]]:
    """The places of the page: those that ask, and those that do not."""
    page = (REPO_ROOT / "docs/order/fiscal-mydata.md").read_text()
    section = page.split("### Who asks before acting")[1]
    first, second = (
        {
            place
            for row in table.splitlines()
            for place in re.findall(r"`([\w.]+)`", row.split("|")[1])
        }
        for table in re.findall(
            r"^\| Place .*\n(?:\|.*\n)+", section, re.MULTILINE
        )[:2]
    )
    return first, second


def test_the_page_lists_every_place():
    asks, does_not = _tables()
    listed = asks | does_not
    found = set(_places())

    assert found - listed == set(), (
        "These act on a myDATA document, or judge by its state, and "
        "docs/order/fiscal-mydata.md does not list them. Ask "
        "open_cancel.why_wait first, or say there why not."
    )
    assert listed - found == set(), "The page lists places that are gone."
    assert asks & does_not == set()


def test_those_that_must_ask_do():
    places = _places()

    assert {
        place for place in _tables()[0] if not places[place] & _QUESTION
    } == set()


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake, FakeStripeRefunds():
        yield fake


@pytest.fixture
def by_hand():
    """A store that issues by hand: nothing happens by itself."""
    with (
        mydata_enabled(auto_submit=False),
        FakeAade() as fake,
        FakeStripeRefunds(),
    ):
        yield fake


def _opened(*documents) -> None:
    """A cancel of each was sent, and nobody knows what became of it."""
    for document in documents:
        type(document).objects.filter(pk=document.pk).update(
            mydata_cancel_unanswered_at=timezone.now()
        )


class _World:
    """One order for each place, and whether the place acts on it."""

    def __init__(self, aade, outbox, returns_in_force, commit, capture):
        self.aade, self.outbox = aade, outbox
        self.commit, self.capture = commit, capture

    def _receipt(self) -> tuple[Order, Invoice]:
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        self.outbox.clear()
        # Nobody was sent it.
        Order.objects.filter(pk=order.pk).update(metadata={})
        return Order.objects.get(pk=order.pk), invoice

    def _refunded(self) -> tuple[Order, Invoice]:
        order, invoice = self._receipt()
        RefundService.refund_order(order, amount=eur("30.00"))
        self.outbox.clear()
        return order, invoice

    def _credited(self) -> tuple[Order, RetailCredit]:
        order, _invoice = self._refunded()
        [credit_id] = create_pending_credits(order.pk)
        assert send_credit_to_mydata(credit_id) is True
        self.outbox.clear()
        Order.objects.filter(pk=order.pk).update(metadata={})
        return Order.objects.get(pk=order.pk), credits_of(order).get()

    def _came_back(self) -> tuple[Order, Invoice]:
        order, invoice = _shipped_acs(self.capture)
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.RETURNED)
        return order, invoice

    def create_pending_credits(self, opened) -> bool:
        order, invoice = self._refunded()
        opened(invoice)
        return create_pending_credits(order.pk) != []

    def _send_credit(self, opened) -> bool:
        order, invoice = self._refunded()
        [credit_id] = create_pending_credits(order.pk)
        opened(invoice)
        send_credit_to_mydata(credit_id)
        return self.aade.credits != []

    def return_receipt_refusal(self, opened) -> bool:
        order, invoice = self._came_back()
        opened(invoice)
        return create_return_receipt(order.pk, by_staff=True) is not None

    def _send_return_receipt(self, opened) -> bool:
        order, invoice = self._came_back()
        receipt = create_return_receipt(order.pk, by_staff=True)
        assert receipt is not None
        opened(invoice)
        send_return_receipt_to_mydata(receipt.pk)
        return self.aade.returns != []

    def _close_returned_movement(self, opened) -> bool:
        order, invoice = self._came_back()
        receipt = create_return_receipt(order.pk, by_staff=True)
        assert receipt is not None
        with patch("order.tasks.returns.tenant_celery.dispatch_on_commit"):
            assert send_return_receipt_to_mydata(receipt.pk) is True
        opened(invoice)
        close_returned_movement(receipt.pk)
        return self.aade.closed != []

    def send_invoice_email(self, opened) -> bool:
        order, invoice = self._receipt()
        opened(invoice)
        send_invoice_email(order.pk)
        return emailed(self.outbox, invoice)

    def send_credit_email(self, opened) -> bool:
        _order, credit = self._credited()
        opened(credit)
        send_credit_email(credit.pk)
        return self.outbox != []

    def _due(self, opened) -> bool:
        order, credit = self._credited()
        opened(credit, credit.invoice)
        return bool(
            {"order.receipt_issued", "order.credit_issued"}
            & {email.type_key for email in emails_due(order)}
        )

    def get_has_invoice(self, opened) -> bool:
        order, invoice = self._receipt()
        opened(invoice)
        return OrderDetailSerializer().get_has_invoice(order)

    def _asked_for(self, opened, action: str) -> bool:
        order, invoice = self._receipt()
        opened(invoice)
        client = APIClient()
        client.force_authenticate(user=order.user)
        status = client.get(reverse(action, args=[order.pk])).status_code
        assert status in (200, 404)
        return status == 200

    def invoice(self, opened) -> bool:
        return self._asked_for(opened, "order-invoice")

    def invoice_download(self, opened) -> bool:
        return self._asked_for(opened, "order-invoice-download")

    def refusal(self, opened) -> bool:
        with mydata_enabled():
            order = _closed()
        opened(order.invoice)
        return kept_goods.refusal(order) is None


@pytest.mark.parametrize(
    "is_open", [True, False], ids=["open", "ended or never sent"]
)
@pytest.mark.parametrize("place", sorted(_tables()[0]))
def test_no_place_acts_while_a_cancel_is_open(
    place,
    is_open,
    by_hand,
    mailoutbox,
    returns_in_force,
    commit,
    django_capture_on_commit_callbacks,
):
    """And each of them does when none is."""
    world = _World(
        by_hand,
        mailoutbox,
        returns_in_force,
        commit,
        django_capture_on_commit_callbacks,
    )
    act: Callable[..., bool] = getattr(world, place.split(".")[1])

    assert act(_opened if is_open else lambda *documents: None) is not is_open


class TestARefundWhileTheReceiptsCancelIsOpen:
    """Staff cancel a receipt issued in error, AADE's answer is lost, and they
    refund the customer."""

    @pytest.fixture
    def refunded(self, aade, mailoutbox):
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        aade.lose_cancel_answers = True
        aade.lists_cancellations = False
        with patch.object(cancel_mydata_invoice, "max_retries", 0):
            assert cancel_receipt_of(order) is False
        mailoutbox.clear()
        RefundService.refund_order(Order.objects.get(pk=order.pk))
        return order, invoice

    @staticmethod
    def _an_hour_later(invoice: Invoice) -> None:
        then = timezone.now() - timedelta(hours=1)
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_cancel_unanswered_at=then, updated_at=then
        )

    def _credit_emails(self, mailoutbox) -> list[str]:
        return [
            attachment[0]
            for message in mailoutbox
            for attachment in message.attachments
            if attachment[0].startswith("CRD-")
        ]

    def test_canceled_after_all_it_is_never_credited(
        self, aade, refunded, mailoutbox
    ):
        order, invoice = refunded
        assert not credits_of(order).exists()

        self._an_hour_later(invoice)
        aade.lists_cancellations = True
        assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.credits == []
        assert not credits_of(order).exists()
        assert self._credit_emails(mailoutbox) == []

    def test_when_it_stands_the_credit_goes_on_by_itself(
        self, aade, refunded, mailoutbox
    ):
        order, invoice = refunded
        aade.cancellations.clear()
        self._an_hour_later(invoice)

        assert retry_receipts_with_mydata() == 1

        credit = credits_of(order).get()
        assert (credit.mydata_status, credit.total) == (
            MyDataStatus.CONFIRMED,
            invoice.total,
        )
        assert self._credit_emails(mailoutbox) == [
            f"{credit.credit_number}.pdf"
        ]

    def test_a_credit_not_sent_yet_is_withdrawn_with_its_receipt(self, by_hand):
        """Its receipt is canceled between its creation and its send."""
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        RefundService.refund_order(order, amount=eur("30.00"))
        [credit_id] = create_pending_credits(order.pk)
        assert cancel_receipt_of(order) is True

        assert send_credit_to_mydata(credit_id) is False

        credit = credits_of(order).get()
        assert (credit.mydata_status, credit.mydata_mark) == (
            MyDataStatus.CANCELED,
            None,
        )
        assert by_hand.credits == []
        assert (
            f"Credit document {credit.credit_number} was not sent to myDATA: "
            f"receipt {invoice.invoice_number}, which it names, was canceled "
            "there first."
        ) in order_notes(order)

    def test_the_sweep_sends_a_credit_that_waited(self, by_hand):
        """In a store that issues by hand too: staff had asked for it."""
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        RefundService.refund_order(order, amount=eur("30.00"))
        create_pending_credits(order.pk)
        then = timezone.now() - timedelta(hours=1)
        credits_of(order).update(updated_at=then)
        # Asked about a moment ago, so the sweep has only the credit to do.
        _opened(invoice)

        assert retry_receipts_with_mydata() == 0
        assert by_hand.credits == []

        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_cancel_unanswered_at=None
        )
        assert retry_receipts_with_mydata() == 1
        assert len(by_hand.credits) == 1

    def test_the_receipt_itself_goes_to_the_customer_once_it_stands(
        self, aade, mailoutbox
    ):
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        mailoutbox.clear()
        Order.objects.filter(pk=order.pk).update(metadata={})
        _opened(invoice)
        self._an_hour_later(invoice)
        send_invoice_email(order.pk)
        assert not emailed(mailoutbox, invoice)

        assert decide_unanswered_cancel("order.invoice", invoice.pk) == "stands"

        assert emailed(mailoutbox, invoice)


def test_a_cancel_is_written_under_the_orders_row(aade):
    """So an act that holds that row has committed before it, or finds it."""
    order = paid_receipt_order()
    invoice = registered_receipt_of(order)

    with CaptureQueriesContext(connection) as queries:
        assert cancel_receipt_of(order) is True

    [intent] = [
        position
        for position, query in enumerate(queries)
        if query["sql"].startswith("UPDATE")
        and '"mydata_cancel_unanswered_at" = \'' in query["sql"]
    ]
    before = [query["sql"] for query in queries[:intent]]
    # In the step that writes it, which begins with its savepoint.
    step = max(
        position
        for position, sql in enumerate(before)
        if sql.startswith("SAVEPOINT")
    )
    assert "order_order" in locked_tables(before[step + 1])
    invoice.refresh_from_db()
    assert invoice.mydata_status == MyDataStatus.CANCELED


class TestStaffSayThatItStands:
    """Nobody can learn whether myDATA canceled it: left to staff."""

    def _press(self, order: Order) -> list[str]:
        request = _admin_request(shows=order)
        OrderAdmin(Order, AdminSite()).issue_credit_documents_now(
            request, object_id=order.pk
        )
        return [str(message) for message in request._messages]

    def test_its_credits_are_issued(self, aade):
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        _opened(invoice)
        RefundService.refund_order(order, amount=eur("30.00"))

        # Not left to them yet: the platform is still asking.
        [said] = self._press(order)
        assert f"whether myDATA canceled {invoice.invoice_number}" in said
        assert aade.credits == []

        Invoice.objects.filter(pk=invoice.pk).update(
            cancel_held_for_staff_at=timezone.now()
        )
        self._press(order)

        assert len(aade.credits) == 1
        invoice.refresh_from_db()
        assert (
            invoice.mydata_cancel_unanswered_at,
            invoice.cancel_held_for_staff_at,
        ) == (None, None)

    @pytest.mark.parametrize("receipt_ends", ["by AADE", "by staff"])
    def test_a_credits_email_waits_for_its_receipt(
        self, aade, mailoutbox, receipt_ends
    ):
        """Staff say that the credit stands while a cancel of its receipt is
        open. Its email goes by itself when the receipt stands, once."""
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        RefundService.refund_order(order, amount=eur("30.00"))
        credit = credits_of(order).get()
        assert credit.mydata_status == MyDataStatus.CONFIRMED
        # The cancel of each was sent before the customer got either.
        Order.objects.filter(pk=order.pk).update(metadata={})
        mailoutbox.clear()
        _opened(credit, invoice)
        RetailCredit.objects.filter(pk=credit.pk).update(
            cancel_held_for_staff_at=timezone.now()
        )

        [said] = self._press(order)

        assert f"whether myDATA canceled {invoice.invoice_number}" in said
        credit.refresh_from_db()
        assert credit.has_open_cancel() is False
        # Whoever asks for it meanwhile.
        assert send_credit_email(credit.pk) is False
        assert "order.credit_issued" not in {
            email.type_key for email in emails_due(order)
        }
        assert mailoutbox == []

        then = timezone.now() - timedelta(hours=1)
        if receipt_ends == "by AADE":
            Invoice.objects.filter(pk=invoice.pk).update(
                mydata_cancel_unanswered_at=then, updated_at=then
            )
            assert retry_receipts_with_mydata() == 1
        else:
            Invoice.objects.filter(pk=invoice.pk).update(
                cancel_held_for_staff_at=then
            )
            self._press(order)
        self._press(order)

        attached = [
            attachment[0]
            for message in mailoutbox
            for attachment in message.attachments
        ]
        assert sorted(attached) == [
            f"{credit.credit_number}.pdf",
            f"{invoice.invoice_number}.pdf",
        ]

    def test_the_movement_of_a_return_receipt_is_closed(
        self,
        aade,
        returns_in_force,
        commit,
        django_capture_on_commit_callbacks,
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.RETURNED)
        aade.close_refusals = ["827"]
        with commit():
            issue_return_receipt(order.pk, by_staff=True)
        receipt = ReturnReceipt.objects.get(order=order)
        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                side_effect=MyDataTransportError("timeout"),
            ),
            patch.object(cancel_mydata_return, "max_retries", 0),
        ):
            assert cancel_mydata_return(receipt.pk) is False
        assert close_returned_movement(receipt.pk) == "cancel_open"
        ReturnReceipt.objects.filter(pk=receipt.pk).update(
            cancel_held_for_staff_at=timezone.now()
        )

        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        receipt.refresh_from_db()
        assert receipt.movement_closed_at is not None
