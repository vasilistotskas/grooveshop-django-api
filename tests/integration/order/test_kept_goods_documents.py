"""One receipt in force for a sale that was put back (#1488), whatever AADE
answered for the first one's credit, and the stores that issue by hand.

Each test names the rows it holds of ``docs/order/kept-goods.md``."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from html import unescape
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.db import OperationalError, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from admin.dashboard.store import queries
from core.utils.i18n import store_language
from order.accounting import cancel_claim
from order.accounting.cancel_claim import document_claim, receipt_claim
from order.accounting.credit_documents import create_pending_credits
from order.accounting.movement import receipt_movement
from order.accounting.mydata.types import ERROR_GOODS_KEPT
from order.accounting.receipt_rules import put_back_without_receipt
from order.enum.status import OrderStatus
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import (
    Document,
    KeptGoodsRefused,
    customer_kept_the_goods,
)
from order.models import Invoice, Order, RetailCredit
from order.models.invoice import MyDataStatus
from order.models.retail_credit import CreditReason
from order.tasks.mydata import (
    cancel_mydata_credit,
    cancel_registered_document,
    send_credit_to_mydata,
)
from order.tasks.receipts import generate_order_invoice
from order.tasks.returns import send_return_receipt_to_mydata
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.integration.order.test_cash_after_close import (
    GIFT,
    TOTAL,
    _collected,
    _order,
    _refund,
)
from tests.integration.order.test_kept_goods import (
    CONFIRMED,
    _cash_parcel,
    _closes,
    _gives_the_card_back,
    _notes,
    _now,
    _receipts,
    _return_receipt,
    _shipped,
)
from tests.integration.shipping.test_replaced_parcel import Parcel
from tests.utils.mydata import FakeAade, mydata_enabled
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_weasyprint"),
    pytest.mark.assert_english,
]


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake:
        yield fake


@pytest.fixture
def staff():
    staff = Client()
    staff.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return staff


def _closed(*, gift: Decimal = Decimal(0)) -> Order:
    order = _order(gift=gift)
    _shipped(order)
    if gift:
        _gives_the_card_back(order, Decimal(20))
    _closes(order)
    _collected(order)
    return order


def _credit(order: Order) -> RetailCredit:
    return RetailCredit.objects.get(order=order, reason=CreditReason.SETTLEMENT)


def _refused(order: Order, why: str) -> None:
    before = (_now(order).status, _receipts(order), _notes(order))
    with pytest.raises(KeptGoodsRefused, match=why):
        customer_kept_the_goods(order)
    assert (_now(order).status, _receipts(order), _notes(order)) == before


class TestR6TheCreditIsNotRegistered:
    @pytest.mark.parametrize(
        "answered",
        [
            {
                "mydata_status": MyDataStatus.REJECTED,
                "mydata_error_code": "203",
            },
            {"mydata_status": MyDataStatus.SUBMITTED},
            {"mydata_status": MyDataStatus.NOT_SENT},
        ],
    )
    def test_refused_until_it_is(self, aade, answered):
        order = _closed()
        credit = RetailCredit.objects.filter(pk=_credit(order).pk)
        mark = credit.get().mydata_mark
        credit.update(mydata_mark=None, **answered)

        _refused(order, "not registered in myDATA yet")

        credit.update(mydata_mark=mark, mydata_status=CONFIRMED)
        customer_kept_the_goods(order)
        assert _receipts(order) == [
            (TOTAL, False, CONFIRMED),
            (TOTAL, True, CONFIRMED),
        ]

    def test_d2_any_credit_of_the_receipt(self, aade):
        """The credit of a refund before the close is refused, the settlement
        of the rest is not."""
        order = _closed(gift=GIFT)
        RetailCredit.objects.filter(
            order=order, reason=CreditReason.REFUND
        ).update(mydata_mark=None, mydata_status=MyDataStatus.REJECTED)

        _refused(order, "not registered in myDATA yet")


class TestTheCreditIsNotCanceledAfterIt:
    def test_the_task_refuses(self, aade):
        order = _closed()
        first = order.invoice
        customer_kept_the_goods(order)

        assert cancel_mydata_credit(_credit(order).pk) is False
        first.refresh_from_db()
        assert (
            cancel_registered_document(cancel_mydata_credit, order, first)
            is False
        )

        assert aade.cancelled == []
        assert _credit(order).mydata_status == CONFIRMED
        for number in (_credit(order).credit_number, first.invoice_number):
            assert f"{number} was not canceled in myDATA" in _notes(order)

    def test_the_button_says_why(self, aade, staff):
        order = _closed()
        customer_kept_the_goods(order)

        answered = staff.post(
            reverse(
                "admin:order_retailcredit_cancel_in_mydata",
                args=[_credit(order).pk],
            ),
            {"_form_submitted": "on"},
        )

        [message] = get_messages(answered.wsgi_request)
        assert "cannot be canceled: the sale of receipt" in str(message)
        assert aade.cancelled == []

    def test_a_credit_of_the_new_receipt_can_be(self, aade):
        order = _closed()
        customer_kept_the_goods(order)
        _refund(order, "TRX-1", "24.00")
        credit = RetailCredit.objects.get(
            order=order, reason=CreditReason.REFUND
        )

        assert cancel_mydata_credit(credit.pk) is True
        assert aade.cancelled == [credit.mydata_mark]


class TestR7OneActAtATime:
    @pytest.mark.parametrize("of", ["credit", "receipt"])
    def test_a_cancel_is_under_way(self, aade, of):
        order = _closed()
        claim = (
            document_claim(_credit(order))
            if of == "credit"
            else receipt_claim(order.pk)
        )
        assert claim.acquire()
        try:
            _refused(order, "at this moment")
        finally:
            claim.release()

        customer_kept_the_goods(order)
        assert _now(order).sale_restored_at is not None

    def test_a_cancel_that_starts_meanwhile_reads_what_it_did(self, aade):
        """The step ends between the click and the cancel's own reading."""
        order = _closed()
        credit = _credit(order)
        take = cancel_claim.take

        def after_the_step(claim, order_id):
            customer_kept_the_goods(order)
            return take(claim, order_id)

        with patch.object(cancel_claim, "take", after_the_step):
            assert cancel_mydata_credit(credit.pk) is False

        assert aade.cancelled == []

    @pytest.mark.parametrize("ended", ["credit canceled", "return registered"])
    def test_what_ends_as_the_claims_are_asked_is_read(self, aade, ended):
        """The act gives its claim up after it wrote what it did, so the
        documents are read once no claim is taken."""
        order = _closed()
        returned = _return_receipt(order, mydata_status=MyDataStatus.REJECTED)

        def just_ended(*_args) -> bool:
            if ended == "credit canceled":
                RetailCredit.objects.filter(order=order).update(
                    mydata_status=MyDataStatus.CANCELED
                )
            else:
                type(returned).objects.filter(pk=returned.pk).update(
                    mydata_mark=1, mydata_status=CONFIRMED
                )
            return False

        with patch.object(cancel_claim, "under_way", just_ended):
            if ended == "return registered":
                _refused(order, "return receipt was issued")
                return
            customer_kept_the_goods(order)

        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]

    def test_the_claim_waits_for_the_orders_row(self, aade):
        """Which the step holds until it commits."""
        order = _closed()
        claim = receipt_claim(order.pk)
        with CaptureQueriesContext(
            connection,
        ) as read:
            assert cancel_claim.take(claim, order.pk)
        claim.release()

        [lock] = [q["sql"] for q in read if "order_order" in q["sql"]]
        assert lock.endswith("FOR UPDATE")

    def test_a_claim_is_given_up_when_the_row_cannot_be_read(self, aade):
        order = _closed()
        with (
            patch.object(
                cancel_claim.Order.objects,
                "select_for_update",
                side_effect=OperationalError,
            ),
            pytest.raises(OperationalError),
        ):
            cancel_claim.take(receipt_claim(order.pk), order.pk)

        assert not receipt_claim(order.pk).locked()


class TestR3AReturnReceipt:
    def test_one_that_aade_refused_is_withdrawn(self, aade):
        order = _closed()
        refused = _return_receipt(
            order, mydata_status=MyDataStatus.REJECTED, mydata_error_code="204"
        )

        customer_kept_the_goods(order)

        refused.refresh_from_db()
        assert (refused.mydata_status, refused.mydata_error_code) == (
            MyDataStatus.CANCELED,
            ERROR_GOODS_KEPT,
        )
        assert f"{refused.return_number} was not sent to myDATA" in _notes(
            order
        )
        # Not by a send that was queued before it either.
        assert send_return_receipt_to_mydata(refused.pk) is False
        assert aade.returns == []

    def test_one_without_an_answer_refuses(self, aade):
        order = _closed()
        _return_receipt(
            order,
            mydata_status=MyDataStatus.SUBMITTED,
            mydata_unanswered_since=timezone.now(),
        )
        _refused(order, "return receipt was issued")


@pytest.mark.usefixtures("returns_in_force")
def test_d4_the_first_receipt_still_has_to_declare_its_movement(
    aade, monkeypatch, django_capture_on_commit_callbacks
):
    order = _cash_parcel("acs", django_capture_on_commit_callbacks)
    parcel = Parcel("acs", order, monkeypatch)
    Invoice.objects.filter(order=order).update(
        mydata_mark=None,
        mydata_status=MyDataStatus.REJECTED,
        mydata_error_code="203",
    )
    Order.objects.filter(pk=order.pk).update(
        shipped_at=timezone.now() - timedelta(days=2)
    )
    Order.objects.filter(pk=order.pk).update(
        tracking_number="EL-B", shipping_carrier="ELTA"
    )
    _closes(_now(order))
    parcel.pays_out()

    customer_kept_the_goods(order)

    first = _now(order).invoice
    with pytest.raises(ValueError, match="before the receipt was registered"):
        receipt_movement(first)
    # One issued since then has none to declare.
    first.created_at = timezone.now()
    assert receipt_movement(first) is None


class TestAStoreThatIssuesByHand:
    @pytest.fixture
    def by_hand(self):
        with mydata_enabled(auto_submit=False), FakeAade() as fake:
            yield fake

    @pytest.fixture
    def order(self, by_hand):
        order = _closed()
        create_pending_credits(order.pk)
        send_credit_to_mydata(_credit(order).pk)
        assert _credit(order).mydata_mark
        return order

    def test_it_is_told_to_issue_it(self, order, staff):
        assert kept_goods.describe(_now(order)).document is Document.NEW_BY_HAND
        url = reverse("admin:order_order_put_sale_back", args=[order.pk])
        page = staff.get(url)
        said = " ".join(unescape(page.content.decode()).split())
        assert "press “Issue receipt (myDATA)” after this" in said
        assert "which the customer is emailed" not in said

        answered = staff.post(
            url,
            {
                "shown": page.context["form"]["shown"].value(),
                "_form_submitted": "on",
            },
        )

        left = "The sale has no receipt yet: press “Issue receipt (myDATA)”."
        assert [str(m) for m in get_messages(answered.wsgi_request)] == [
            f"The sale of order {order.pk} is put back.",
            left,
        ]
        with translation.override(store_language()):
            assert str(kept_goods.left_to_do(_now(order))) in _notes(order)

    def test_it_finds_the_order_until_it_does(self, order, staff):
        def found() -> tuple[int, bool]:
            page = staff.get(
                reverse("admin:order_order_changelist"), {"books": "put_back"}
            )
            return (
                queries.attention_counts.compute()["sales_without_receipt"],
                order.pk in {o.pk for o in page.context["cl"].result_list},
            )

        assert found() == (0, False)
        customer_kept_the_goods(order)
        assert _receipts(order) == [(TOTAL, False, CONFIRMED)]
        assert found() == (1, True)

        generate_order_invoice(order.pk)

        assert _receipts(order)[1][:2] == (TOTAL, True)
        assert found() == (0, False)
        # Issued in error and canceled in myDATA: it owes one again.
        Invoice.objects.in_force().filter(order=order).update(
            mydata_status=MyDataStatus.CANCELED
        )
        assert found() == (1, True)

    def test_what_owes_none_is_not_listed(self, order):
        customer_kept_the_goods(order)
        assert put_back_without_receipt().exists()
        with mydata_enabled(ready=False):
            assert not put_back_without_receipt().exists()

        _refund(order, "TRX-1")
        assert not put_back_without_receipt().exists()

    def test_one_it_issues_outside_is_not_listed(self, order):
        Order.objects.filter(pk=order.pk).update(document_type="INVOICE")
        customer_kept_the_goods(order)
        assert not put_back_without_receipt().exists()


def test_a_store_that_issues_by_itself_has_nothing_left_to_do(aade):
    order = _closed()
    assert kept_goods.describe(_now(order)).document is Document.NEW
    customer_kept_the_goods(order)
    assert "has no receipt yet" not in _notes(order)
    assert not put_back_without_receipt().exists()
    assert _now(order).status == OrderStatus.COMPLETED
