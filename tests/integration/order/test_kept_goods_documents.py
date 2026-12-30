"""One receipt in force for a sale that was put back (#1488), whatever AADE
answered for the first one's credit, and the stores that issue by hand.

Each test names the rows it holds of ``docs/order/kept-goods.md``."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from html import unescape
from unittest.mock import call, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.messages import get_messages
from django.db import OperationalError, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext

from admin.dashboard.store import queries
from core.utils.i18n import store_language
from loyalty.enum import TransactionType
from loyalty.factories.transaction import PointsTransactionFactory
from order.accounting import cancel_claim
from order.accounting.cancel_claim import document_claim, receipt_claim
from order.accounting.credit_documents import create_pending_credits
from order.accounting.movement import receipt_movement
from order.accounting.mydata import (
    MyDataAuthError,
    MyDataNotListedError,
    MyDataTransportError,
    service,
)
from order.accounting.mydata.types import ERROR_GOODS_KEPT
from order.accounting.receipt_rules import (
    receipt_refusal,
    sales_without_receipt,
)
from order.admin.order import OrderAdmin
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import (
    Document,
    KeptGoodsRefused,
    customer_kept_the_goods,
)
from order.models import Invoice, Order, RetailCredit
from order.models.invoice import MyDataStatus
from order.models.retail_credit import CreditReason
from order.payments.offline_settlement import OfflineSettlementService
from order.tasks.mydata import (
    cancel_mydata_credit,
    cancel_registered_document,
    decide_unanswered_cancel,
    retry_receipts_with_mydata,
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
from tests.integration.order.test_receipt_with_movement_cancel import (
    _admin_request,
)
from tests.integration.shipping.test_replaced_parcel import Parcel
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import cancel_receipt_of, eur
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


def _unregistered(order: Order, reason: CreditReason, **registration):
    """The credit of *order* for *reason*, as AADE left it; its MARK."""
    credit = RetailCredit.objects.filter(order=order, reason=reason)
    mark = credit.get().mydata_mark
    credit.update(mydata_mark=None, **registration)
    return credit, mark


REFUSED_BY_AADE = {
    "mydata_status": MyDataStatus.REJECTED,
    "mydata_error_code": "203",
}


class TestR6AadeMayHoldTheCredit:
    @pytest.mark.parametrize(
        "registration",
        [
            {"mydata_status": MyDataStatus.SUBMITTED},
            {
                "mydata_status": MyDataStatus.REJECTED,
                "mydata_error_code": "228",
            },
            # Refused later, but an earlier send of it was never answered.
            REFUSED_BY_AADE | {"mydata_unanswered_since": timezone.now()},
        ],
    )
    def test_refused_until_it_is_known(self, aade, registration):
        order = _closed()
        credit, mark = _unregistered(
            order, CreditReason.SETTLEMENT, **registration
        )

        _refused(order, "The platform asks again by itself")

        credit.update(
            mydata_mark=mark,
            mydata_status=CONFIRMED,
            mydata_error_code="",
            mydata_unanswered_since=None,
        )
        customer_kept_the_goods(order)
        assert _receipts(order) == [
            (TOTAL, False, CONFIRMED),
            (TOTAL, True, CONFIRMED),
        ]

    def test_a_store_that_switched_mydata_off_reads_how_to_find_out(self, aade):
        order = _closed()
        _unregistered(
            order,
            CreditReason.SETTLEMENT,
            mydata_status=MyDataStatus.SUBMITTED,
        )
        with mydata_enabled(ready=False):
            _refused(order, "only while myDATA is on in the store settings")

    def test_d2_the_credit_of_a_refund(self, aade):
        """The close's is registered, the one of the refund before it is not:
        the button sends it again. A store without the button goes on, and the
        20 stay owed as they were."""
        order = _closed(gift=GIFT)
        _unregistered(order, CreditReason.REFUND, **REFUSED_BY_AADE)

        _refused(order, "Issue credit documents")

        with mydata_enabled(ready=False):
            customer_kept_the_goods(order)
        assert _now(order).sale_restored_at is not None


class TestD8AadeNeverHadTheCredit:
    @pytest.mark.parametrize("ready", [True, False])
    @pytest.mark.parametrize(
        "registration",
        [REFUSED_BY_AADE, {"mydata_status": MyDataStatus.NOT_SENT}],
    )
    def test_it_is_withdrawn_and_the_first_receipt_stands(
        self, aade, ready, registration
    ):
        order = _closed()
        credit, _mark = _unregistered(
            order, CreditReason.SETTLEMENT, **registration
        )
        sent = len(aade.credits)
        assert kept_goods.describe(_now(order)).document is Document.FIRST

        with mydata_enabled(ready=ready):
            customer_kept_the_goods(order)

        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert (credit.get().mydata_status, credit.get().mydata_error_code) == (
            MyDataStatus.CANCELED,
            ERROR_GOODS_KEPT,
        )
        invoice = _now(order).invoice
        assert invoice is not None
        with translation.override(store_language()):
            assert gettext(
                "Credit document %(credit)s was never registered in "
                "myDATA, so it is withdrawn and receipt %(receipt)s "
                "stands."
            ) % {
                "credit": credit.get().credit_number,
                "receipt": invoice.invoice_number,
            } in _notes(order)
        # Not by a send that was queued before it, nor by the staff's button.
        assert send_credit_to_mydata(credit.get().pk) is False
        create_pending_credits(order.pk)
        assert len(aade.credits) == sent
        assert RetailCredit.objects.filter(order=order).count() == 1

    def test_a_refund_after_it_is_credited_on_that_receipt(self, aade):
        order = _closed()
        _unregistered(order, CreditReason.SETTLEMENT, **REFUSED_BY_AADE)
        customer_kept_the_goods(order)

        _refund(order, "TRX-1", "24.00")

        credit = RetailCredit.objects.get(
            order=order, reason=CreditReason.REFUND
        )
        assert (credit.total.amount, credit.mydata_status) == (24, CONFIRMED)
        assert credit.invoice == _now(order).invoice


class TestR9ACancelWithoutAnAnswer:
    """Staff cancel the close's credit and AADE's answer is lost: whether the
    first receipt stands again is not known."""

    @pytest.fixture
    def lost(self, aade):
        """AADE canceled it; the retries are spent."""
        order = _closed()
        aade.lose_cancel_answers = True
        with patch.object(cancel_mydata_credit, "max_retries", 0):
            assert cancel_mydata_credit(_credit(order).pk) is False
        aade.lose_cancel_answers = False
        assert _credit(order).mydata_status == CONFIRMED
        return order

    @staticmethod
    def _asked(order: Order, *, hours_ago: int) -> None:
        then = timezone.now() - timedelta(hours=hours_ago)
        RetailCredit.objects.filter(order=order).update(
            mydata_cancel_unanswered_at=then, updated_at=then
        )

    def test_the_step_waits_and_the_sweep_finds_out(self, aade, lost):
        _refused(lost, "whether myDATA canceled CRD-")
        credit = _credit(lost)
        with mydata_enabled(ready=False):
            _refused(lost, "only while myDATA is on in the store settings")

        self._asked(lost, hours_ago=1)
        with patch(
            "order.tasks.mydata.tenant_celery.dispatch_on_commit"
        ) as queued:
            retry_receipts_with_mydata()
        assert queued.call_args_list == [
            call(decide_unanswered_cancel, ["order.retailcredit", credit.pk])
        ]
        assert (
            decide_unanswered_cancel("order.retailcredit", credit.pk)
            == "canceled"
        )

        credit = _credit(lost)
        assert credit.mydata_status == MyDataStatus.CANCELED
        assert (
            credit.mydata_cancellation_mark
            == aade.cancellations[credit.mydata_mark]
        )
        assert f"{credit.credit_number} cancelled in myDATA" in _notes(lost)
        # D3: AADE has the first receipt in force, and it is the sale's.
        customer_kept_the_goods(lost)
        assert _receipts(lost) == [(TOTAL, True, CONFIRMED)]
        assert len(aade.cancelled) == 1

    def test_one_that_never_arrived(self, aade, lost):
        """AADE holds no cancellation. Until no cancel can still land, that
        says nothing."""
        aade.cancellations.clear()
        credit = _credit(lost)
        assert (
            decide_unanswered_cancel("order.retailcredit", credit.pk)
            == "not_known"
        )
        _refused(lost, "whether myDATA canceled")

        self._asked(lost, hours_ago=1)
        assert (
            decide_unanswered_cancel("order.retailcredit", credit.pk)
            == "stands"
        )

        assert "was never made, and the document stands" in _notes(lost)
        customer_kept_the_goods(lost)
        assert _receipts(lost) == [
            (TOTAL, False, CONFIRMED),
            (TOTAL, True, CONFIRMED),
        ]
        assert (
            decide_unanswered_cancel("order.retailcredit", credit.pk)
            == "decided_already"
        )

    def test_a_second_cancel_records_the_first(self, aade, lost):
        """AADE answers it with error 251, already canceled."""
        assert cancel_mydata_credit(_credit(lost).pk) is True

        credit = _credit(lost)
        assert (credit.mydata_status, credit.mydata_cancel_unanswered_at) == (
            MyDataStatus.CANCELED,
            None,
        )

    def test_of_the_receipt_too(self, aade, lost):
        """A cancel of the receipt itself, staff's "issued in error"."""
        aade.cancellations.clear()
        self._asked(lost, hours_ago=1)
        decide_unanswered_cancel("order.retailcredit", _credit(lost).pk)
        Invoice.objects.filter(order=lost).update(
            mydata_cancel_unanswered_at=timezone.now()
        )
        _refused(lost, "whether myDATA canceled INV-")

    def test_a_process_that_stopped_in_the_call(self, aade):
        order = _closed()
        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                side_effect=SystemExit,
            ),
            pytest.raises(SystemExit),
        ):
            cancel_mydata_credit(_credit(order).pk)

        _refused(order, "whether myDATA canceled")

    @pytest.mark.parametrize("before", [None, timezone.now()])
    @pytest.mark.parametrize(
        "answer",
        [
            MyDataAuthError("no", code="401"),
            (
                b"<ResponseDoc><response><index>1</index>"
                b"<statusCode>ValidationError</statusCode><errors><error>"
                b"<message>not now</message><code>255</code></error></errors>"
                b"</response></ResponseDoc>"
            ),
        ],
        ids=["credentials", "refused"],
    )
    def test_an_answer_decides_its_own_cancel_only(self, aade, answer, before):
        """The one before it, which had none, is still not decided."""
        order = _closed()
        RetailCredit.objects.filter(order=order).update(
            mydata_cancel_unanswered_at=before
        )
        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                side_effect=[answer],
            ),
            patch.object(cancel_mydata_credit, "max_retries", 0),
        ):
            assert cancel_mydata_credit(_credit(order).pk) is False

        assert _credit(order).mydata_cancel_unanswered_at == before

    @pytest.mark.parametrize("listed", [True, False])
    def test_already_canceled_is_no_refusal(self, aade, listed):
        """Error 251 to a cancel that is the first we know of: it was canceled
        in AADE's own page. Until the listing shows the mark it is not known
        here either, however long ago that was, up to a day."""
        order = _closed()
        credit = _credit(order)
        aade.cancellations[credit.mydata_mark] = 1
        aade.lists_cancellations = False
        listing = (
            nullcontext()
            if listed
            else patch(
                "order.accounting.mydata.service.find_cancellation_mark",
                side_effect=MyDataNotListedError("not listed"),
            )
        )
        with (
            listing,
            patch.object(cancel_mydata_credit, "max_retries", 0),
        ):
            assert cancel_mydata_credit(credit.pk) is False
            assert "myDATA refused to cancel" not in _notes(order)
            _refused(order, "whether myDATA canceled")
            self._asked(order, hours_ago=20)
            assert (
                decide_unanswered_cancel("order.retailcredit", credit.pk)
                == "not_known"
            )
            _refused(order, "whether myDATA canceled")
            self._asked(order, hours_ago=25)
            assert (
                decide_unanswered_cancel("order.retailcredit", credit.pk)
                == "canceled"
            )

        assert "lists no MARK for it" in _notes(order)
        customer_kept_the_goods(order)
        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]

    @pytest.mark.parametrize(
        ("error", "why"),
        [
            (
                MyDataNotListedError("not listed"),
                "does not list it for the store's current credentials",
            ),
            (
                MyDataAuthError("no", code="401"),
                "refuses the store's current credentials",
            ),
        ],
    )
    def test_one_aade_never_shows_is_left_to_staff(
        self, aade, lost, caplog, error, why
    ):
        """The store's credentials changed. Asked for a day in silence, then
        one note and one line in the log, and the sweep asks no more."""
        credit = _credit(lost)

        def asks() -> str:
            return decide_unanswered_cancel("order.retailcredit", credit.pk)

        with (
            patch(
                "order.accounting.mydata.service.find_cancellation_mark",
                side_effect=error,
            ),
            caplog.at_level(logging.ERROR),
        ):
            # AADE did not answer at all for a day: no question failed yet.
            self._asked(lost, hours_ago=25)
            assert [asks(), asks()] == ["not_known"] * 2
            # To the back of the sweep.
            assert _credit(lost).updated_at > credit.updated_at
            assert (caplog.records, why in _notes(lost)) == ([], False)

            RetailCredit.objects.filter(pk=credit.pk).update(
                cancel_asks_failed_since=timezone.now() - timedelta(hours=25)
            )
            assert [asks(), asks()] == ["held_for_staff"] * 2
            assert _credit(lost).cancel_asks_failed_since is None

        assert len(caplog.records) == 1
        assert _notes(lost).count(why) == 1
        assert '"Cancel in myDATA (issued in error)" on its page' in _notes(
            lost
        )
        self._asked(lost, hours_ago=25)
        with patch(
            "order.tasks.mydata.tenant_celery.dispatch_on_commit"
        ) as queued:
            retry_receipts_with_mydata()
        assert queued.call_args_list == []
        _refused(lost, "the order's history says what to do")

        # The way out the note names: AADE shows it again.
        assert cancel_mydata_credit(credit.pk) is True
        assert _credit(lost).cancel_held_for_staff_at is None
        customer_kept_the_goods(lost)
        assert _receipts(lost) == [(TOTAL, True, CONFIRMED)]

    def test_one_that_stalled_before_it_was_sent_is_not_sent(self, aade):
        """Its worker slept past the window, the sweep found no cancel, and
        the sale was put back with a new receipt."""
        order = _closed()
        stamp = service.persist_cancel_intent

        def and_stalls(credit: RetailCredit):
            earlier = stamp(credit)
            credit.mydata_cancel_unanswered_at -= timedelta(hours=1)
            self._asked(order, hours_ago=1)
            return earlier

        with (
            patch.object(service, "persist_cancel_intent", and_stalls),
            patch.object(cancel_mydata_credit, "max_retries", 0),
        ):
            assert cancel_mydata_credit(_credit(order).pk) is False
        assert aade.cancelled == []

        assert (
            decide_unanswered_cancel("order.retailcredit", _credit(order).pk)
            == "stands"
        )
        customer_kept_the_goods(order)
        # The retry reads what stands now.
        assert cancel_mydata_credit(_credit(order).pk) is False
        assert aade.cancelled == []
        assert _receipts(order) == [
            (TOTAL, False, CONFIRMED),
            (TOTAL, True, CONFIRMED),
        ]

    def test_a_new_cancel_is_asked_about_again(self, aade, lost):
        """One that gets no answer either: the hold was the last one's."""
        RetailCredit.objects.filter(order=lost).update(
            cancel_held_for_staff_at=timezone.now()
        )
        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                side_effect=MyDataTransportError("timeout"),
            ),
            patch.object(cancel_mydata_credit, "max_retries", 0),
        ):
            assert cancel_mydata_credit(_credit(lost).pk) is False

        assert _credit(lost).cancel_held_for_staff_at is None
        _refused(lost, "The platform asks again by itself")


class TestTheCreditIsNotCanceledAfterIt:
    def test_the_task_refuses(self, aade):
        order = _closed()
        first = order.invoice
        assert first is not None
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
                reverse("admin:order_order_changelist"), {"books": "no_receipt"}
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

        assert _receipts(order)[1:] == [(TOTAL, True, CONFIRMED)]
        assert found() == (0, False)
        # Issued in error and canceled in myDATA: it owes one again.
        assert cancel_receipt_of(order) is True
        assert found() == (1, True)

    def test_one_canceled_since_gives_its_place_to_the_next(
        self, order, by_hand, mailoutbox
    ):
        def pressed() -> list[tuple[Decimal, bool, str]]:
            OrderAdmin(Order, AdminSite()).issue_receipt_now(
                _admin_request(), object_id=order.pk
            )
            return _receipts(order)

        customer_kept_the_goods(order)
        first = (TOTAL, False, CONFIRMED)
        assert pressed() == [first, (TOTAL, True, CONFIRMED)]
        assert cancel_receipt_of(order) is True
        canceled = _now(order).invoice
        mailoutbox.clear()

        there = [
            first,
            (TOTAL, False, MyDataStatus.CANCELED),
            (TOTAL, True, CONFIRMED),
        ]
        assert pressed() == there
        assert not sales_without_receipt().exists()
        new = _now(order).invoice
        assert new is not None
        assert canceled is not None
        assert (new.movement, new.mydata_mark != canceled.mydata_mark) == (
            {},
            True,
        )
        assert [
            name for mail in mailoutbox for name, *_rest in mail.attachments
        ] == [f"{new.invoice_number}.pdf"]
        # That one stands: pressed again, nothing follows.
        assert pressed() == there

    def test_one_canceled_after_all_went_back_keeps_its_place(
        self, order, by_hand
    ):
        """There is no sale left to document."""
        customer_kept_the_goods(order)
        generate_order_invoice(order.pk)
        _refund(order, "TRX-1")
        Invoice.objects.in_force().filter(order=order).update(
            mydata_status=MyDataStatus.CANCELED
        )
        before = _receipts(order)

        generate_order_invoice(order.pk)
        request = _admin_request()
        OrderAdmin(Order, AdminSite()).issue_receipt_now(
            request, object_id=order.pk
        )

        assert _receipts(order) == before
        [said] = [str(message) for message in request._messages]
        assert "refunded in full" in said

    def test_the_list_asks_once_however_many_were_paid_back(self, by_hand):
        def reads() -> int:
            order = _order()
            _shipped(order, receipt=False)
            _closes(order)
            OfflineSettlementService.settle_cod_payment(
                _now(order),
                amount=order.amount_due,
                provider="acs_cod",
                reference=f"99{order.pk}",
            )
            customer_kept_the_goods(order)
            _refund(order, f"TRX-{order.pk}")
            with CaptureQueriesContext(connection) as queries:
                assert not sales_without_receipt().exists()
            return len(queries)

        assert reads() == reads() == reads()

    def test_one_whose_cash_all_went_back_is_not_listed(self, by_hand):
        """Its receipt is refused as refunded in full, though the points the
        customer paid with are still the store's."""
        order = _order(user=UserAccountFactory())
        order.items.update(discount_allocation=eur("10.00"))
        Order.objects.filter(pk=order.pk).update(
            loyalty_discount=eur("10.00"), amount_due=eur("114.00")
        )
        PointsTransactionFactory(
            user=order.user,
            points=-100,
            transaction_type=TransactionType.REDEEM,
            reference_order=order,
        )
        order = _now(order)
        _shipped(order, receipt=False)
        _closes(order)
        _collected(order)
        customer_kept_the_goods(order)
        assert sales_without_receipt().exists()

        _refund(order, "TRX-1", "114.00")

        assert _now(order).payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert "refunded in full" in str(receipt_refusal(_now(order)))
        assert not sales_without_receipt().exists()

    def test_what_owes_none_is_not_listed(self, order):
        customer_kept_the_goods(order)
        assert sales_without_receipt().exists()
        with mydata_enabled(ready=False):
            assert not sales_without_receipt().exists()

        _refund(order, "TRX-1")
        assert not sales_without_receipt().exists()

    def test_one_it_issues_outside_is_not_listed(self, order):
        Order.objects.filter(pk=order.pk).update(document_type="INVOICE")
        customer_kept_the_goods(order)
        assert not sales_without_receipt().exists()


def test_a_store_that_issues_by_itself_has_nothing_left_to_do(aade):
    order = _closed()
    assert kept_goods.describe(_now(order)).document is Document.NEW
    customer_kept_the_goods(order)
    assert "has no receipt yet" not in _notes(order)
    assert not sales_without_receipt().exists()
    assert _now(order).status == OrderStatus.COMPLETED
