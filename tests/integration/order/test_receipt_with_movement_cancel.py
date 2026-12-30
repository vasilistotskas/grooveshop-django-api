"""A receipt with movement whose order is canceled before the pickup: it
is canceled in myDATA, not credited, also when AADE refuses the cancel or
cannot see the receipt.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.utils import timezone, translation
from extra_settings.models import Setting

from order.accounting.movement import (
    loading_address,
)
from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataTransportError,
)
from order.accounting.mydata.types import (
    ERROR_MARK_NOT_FOUND,
)
from order.accounting.receipt_rules import (
    receipt_issuable,
)
from order.admin.order import OrderAdmin
from order.lifecycle.cancel import OrderCancellation
from order.models import RetailCredit
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.models.retail_credit import CreditReason
from order.tasks.credit_receipts import (
    issue_pending_credits,
    settle_canceled_receipt,
)
from order.tasks.mydata import (
    retry_receipts_with_mydata,
    send_invoice_to_mydata,
)
from order.tasks.periodic import finish_pending_shipment_cancels
from shipping.exceptions import CarrierError, CarrierUnavailableError
from tests.utils.mydata import (
    FakeAade,
    mydata_enabled,
)
from tests.utils.receipt_movement import (
    acs_order,
    cod_order,
    emailed,
    issue_receipt_of,
    listing,
    listing_patch,
    order_notes,
    registered_cod_receipt,
    staff_cancel,
    unanswered_with_movement,
    untouched_for_a_while,
)
from user.factories import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_weasyprint"),
]


def _past_the_retry_window(invoice) -> None:
    """Registered longer ago than a 301 to its cancel is retried for."""
    Invoice.objects.filter(pk=invoice.pk).update(
        mydata_confirmed_at=timezone.now()
        - timedelta(minutes=settings.MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES + 1)
    )


#: AADE's answer to a CancelInvoice of a MARK it does not show the cancel.
_NOT_FOUND = (
    b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
    b"<index>1</index><statusCode>ValidationError</statusCode>"
    b"<errors><error><message>Invoice with MARK 1 not found for VAT "
    b"number 1</message><code>301</code></error></errors>"
    b"</response></ResponseDoc>"
)


def _out_of_sight(order) -> list[str]:
    return [
        note
        for note in order_notes(order)
        if "It is not known whether INV-" in note and "does not list" in note
    ]


def _errors(caplog) -> list[str]:
    return [
        record.message
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


def _about(order, why: str) -> list[str]:
    return [note for note in order_notes(order) if why in note]


def _failing_for(invoice, **how_long: int) -> None:
    """The first question about its cancel failed *how_long* ago: the row the
    sweep wrote then."""
    invoice.refresh_from_db()
    assert invoice.cancel_asks_failed_since is not None
    Invoice.objects.filter(pk=invoice.pk).update(
        cancel_asks_failed_since=timezone.now() - timedelta(**how_long)
    )


def _answer(answer):
    if isinstance(answer, Exception):
        raise answer
    return answer


def _admin_request(data=None, *, shows: Order | None = None):
    """The POST of a dialog; of one that names a receipt, it is the one that
    the order *shows* had when it opened."""
    data = {**(data or {}), "_form_submitted": "on"}
    if shows is not None and shows.invoice is not None:
        data["receipt"] = shows.invoice.pk
    request = RequestFactory().post("/admin/order/order/", data)
    request.user = UserAccountFactory(is_staff=True, is_superuser=True)
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


@pytest.mark.usefixtures("dispatch_point")
class TestCanceledBeforeThePickup:
    def test_the_receipt_is_canceled_in_mydata_and_not_credited(
        self, django_capture_on_commit_callbacks
    ):

        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )
            issue_pending_credits(order.id)

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []
        assert not RetailCredit.objects.filter(order=order).exists()

    def test_a_customer_cancel_settles_it_at_once(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            with (
                patch(
                    "shipping.services.ShippingService.cancel_shipment",
                    return_value=True,
                ),
                django_capture_on_commit_callbacks(execute=True),
            ):
                OrderCancellation.cancel_order(order, "no longer needed")

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []

    def test_the_pending_cancel_sweep_settles_it_once_the_courier_answers(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                side_effect=CarrierUnavailableError("ACS is down"),
            )
            invoice.refresh_from_db()
            assert invoice.cancel_requested_at is not None
            assert aade.cancelled == []
            type(order).objects.filter(pk=order.pk).update(
                status_updated_at=timezone.now() - timedelta(hours=1)
            )
            with (
                patch(
                    "shipping.services.ShippingService.cancel_shipment",
                    return_value=True,
                ),
                django_capture_on_commit_callbacks(execute=True),
            ):
                finish_pending_shipment_cancels()

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]

    def test_a_parcel_the_courier_could_not_stop_is_credited_and_delivered(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                side_effect=CarrierError("voucher on a pickup list"),
            )

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert invoice.cancel_requested_at is None
        assert aade.cancelled == []
        # The unpaid COD order closed: one settlement credit, as before.
        assert len(aade.credits) == 1
        # The receipt stands, so it reaches the customer with its credit.
        assert invoice.is_deliverable()
        assert emailed(mailoutbox, invoice)

    def test_a_receipt_with_a_credit_is_never_canceled(
        self, django_capture_on_commit_callbacks
    ):
        """Money went back before the pickup: the receipt was used, so the
        rest of it goes the credit path."""

        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            RetailCredit.objects.create(
                order=order,
                invoice=invoice,
                reason=CreditReason.SETTLEMENT,
                credit_number="CRD-2026-900747",
            )
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )

        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert aade.cancelled == []

    def test_no_answer_from_mydata_keeps_it_set_aside_for_the_sweep(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                return_value=True,
            )
            with (
                patch(
                    "order.accounting.mydata.client.MyDataClient."
                    "cancel_invoice",
                    side_effect=MyDataTransportError("timeout"),
                ),
                pytest.raises(MyDataTransportError),
            ):
                settle_canceled_receipt(order.id)
            invoice.refresh_from_db()
            assert invoice.cancel_requested_at is not None
            assert invoice.mydata_status == MyDataStatus.CONFIRMED
            untouched_for_a_while(invoice)
            with django_capture_on_commit_callbacks(execute=True):
                assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []

    def test_a_lost_cancel_answer_never_ends_as_cancel_and_credit(
        self, django_capture_on_commit_callbacks
    ):
        """AADE canceled it and the answer was lost; the retry is refused
        as already canceled, and AADE's own record settles it."""
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            aade.lose_cancel_answers = True
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                return_value=True,
            )
            with pytest.raises(MyDataTransportError):
                settle_canceled_receipt(order.id)
            invoice.refresh_from_db()
            assert invoice.mydata_status == MyDataStatus.CONFIRMED
            with django_capture_on_commit_callbacks(execute=True):
                assert settle_canceled_receipt(order.id) == "canceled"

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert (
            invoice.mydata_cancellation_mark
            == aade.cancellations[invoice.mydata_mark]
        )
        assert aade.credits == []

    @pytest.fixture
    def canceled_unseen(self, django_capture_on_commit_callbacks):
        """AADE canceled it, the answer was lost, and its listing does not show
        the cancellation yet; the retry got error 251, already canceled."""
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            aade.lose_cancel_answers = True
            aade.lists_cancellations = False
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                return_value=True,
            )
            with pytest.raises(MyDataTransportError):
                settle_canceled_receipt(order.id)
            with django_capture_on_commit_callbacks(execute=True):
                assert settle_canceled_receipt(order.id) == "cancel_not_known"
            yield aade, order, invoice

    def test_not_known_yet_is_not_that_it_stands(
        self, canceled_unseen, django_capture_on_commit_callbacks, mailoutbox
    ):
        """It stays set aside, and the next sweep finds the cancellation: one
        canceled receipt, no credit, and nothing to the customer."""
        aade, order, invoice = canceled_unseen
        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is not None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        asked_at = invoice.mydata_cancel_unanswered_at

        untouched_for_a_while(invoice)
        aade.lists_cancellations = True
        with django_capture_on_commit_callbacks(execute=True):
            assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert asked_at is not None
        assert (
            invoice.mydata_status,
            invoice.mydata_cancellation_mark,
            invoice.mydata_cancel_unanswered_at,
        ) == (
            MyDataStatus.CANCELED,
            aade.cancellations[invoice.mydata_mark],
            None,
        )
        assert aade.cancelled == [invoice.mydata_mark]
        assert not RetailCredit.objects.filter(order=order).exists()
        assert not emailed(mailoutbox, invoice)

    def test_aades_word_is_enough_after_a_day(
        self,
        canceled_unseen,
        django_capture_on_commit_callbacks,
        settings,
        caplog,
    ):
        """It said twice that the receipt is canceled and never lists the
        mark. However often it is asked, the day counts from the first 251."""
        aade, order, invoice = canceled_unseen
        first_asked = Invoice.objects.get(
            pk=invoice.pk
        ).mydata_cancel_unanswered_at
        with caplog.at_level(logging.ERROR):
            assert settle_canceled_receipt(order.id) == "cancel_not_known"
        assert caplog.records == []
        invoice.refresh_from_db()
        assert invoice.mydata_cancel_unanswered_at == first_asked

        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_cancel_unanswered_at=timezone.now()
            - timedelta(hours=settings.MYDATA_CANCEL_ASK_HOURS, minutes=1)
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert settle_canceled_receipt(order.id) == "canceled"

        invoice.refresh_from_db()
        assert (invoice.mydata_status, invoice.mydata_cancellation_mark) == (
            MyDataStatus.CANCELED,
            None,
        )
        assert aade.credits == []
        assert any("error 251" in note for note in order_notes(order))

    def test_credentials_aade_refuses_keep_it_set_aside_and_tell_staff(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            with patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                side_effect=MyDataAuthError("subscription key rejected"),
            ):
                staff_cancel(
                    order,
                    django_capture_on_commit_callbacks,
                    return_value=True,
                )

        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is not None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert aade.credits == []
        # Asked again by the sweep, for a day in silence.
        assert not any("credentials" in note for note in order_notes(order))

    @pytest.mark.parametrize(
        ("courier", "answers", "why"),
        [
            (
                {"return_value": True},
                {"cancel_invoice": MyDataAuthError("subscription rejected")},
                "refuses the store's current credentials",
            ),
            (
                {"side_effect": CarrierError("voucher on a pickup list")},
                {"request_transmitted_docs": listing()},
                "does not list it for the store's current credentials",
            ),
        ],
        ids=["credentials refused", "not stopped and not listed"],
    )
    def test_one_nobody_can_settle_is_left_to_staff_after_a_day(
        self,
        django_capture_on_commit_callbacks,
        settings,
        caplog,
        courier,
        answers,
        why,
    ):
        """One note and one line in the log, whatever the sweeps before it. The
        day counts from the first question that failed: the courier may have
        answered long after the order was canceled."""
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                **courier,
            )
            Invoice.objects.filter(pk=invoice.pk).update(
                cancel_requested_at=timezone.now() - timedelta(hours=30)
            )
            [(call, answer)] = answers.items()
            with (
                patch(
                    f"order.accounting.mydata.client.MyDataClient.{call}",
                    side_effect=lambda *args, **kwargs: _answer(answer),
                ),
                caplog.at_level(logging.ERROR, logger="order"),
            ):
                assert [
                    settle_canceled_receipt(order.id) for _ in range(3)
                ] == ["not_known"] * 3
                assert (_errors(caplog), _about(order, why)) == ([], [])

                _failing_for(
                    invoice, hours=settings.MYDATA_CANCEL_ASK_HOURS, minutes=1
                )
                assert [
                    settle_canceled_receipt(order.id) for _ in range(3)
                ] == ["held_for_staff"] * 3

        assert len(_errors(caplog)) == 1
        assert len(_about(order, why)) == 1
        assert aade.credits == []

    def test_an_answer_ends_the_failed_questions(
        self, canceled_unseen, settings
    ):
        """The credentials were refused for a while, and work again: a refusal
        after that is the first of its own."""
        _aade, order, invoice = canceled_unseen
        Invoice.objects.filter(pk=invoice.pk).update(
            cancel_asks_failed_since=timezone.now()
            - timedelta(hours=settings.MYDATA_CANCEL_ASK_HOURS - 1)
        )

        assert settle_canceled_receipt(order.id) == "cancel_not_known"

        invoice.refresh_from_db()
        assert invoice.cancel_asks_failed_since is None

    def test_one_left_to_staff_is_settled_when_its_order_is_canceled(
        self, django_capture_on_commit_callbacks
    ):
        """Staff's own cancel of the receipt had been left to them. The order's
        cancel asks anew, and by then myDATA shows the receipt."""
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            Invoice.objects.filter(pk=invoice.pk).update(
                mydata_cancel_unanswered_at=timezone.now() - timedelta(days=2),
                cancel_held_for_staff_at=timezone.now() - timedelta(days=1),
            )
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]

    def test_a_refused_cancel_is_noted_and_credited(
        self, django_capture_on_commit_callbacks
    ):
        refusal = (
            b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
            b"<index>1</index><statusCode>ValidationError</statusCode>"
            b"<errors><error><message>cannot be cancelled</message>"
            b"<code>279</code></error></errors></response></ResponseDoc>"
        )
        with mydata_enabled(), FakeAade() as aade:
            order, _invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            with patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                return_value=refusal,
            ):
                staff_cancel(
                    order,
                    django_capture_on_commit_callbacks,
                    return_value=True,
                )

        assert len(aade.credits) == 1
        assert any("279" in note for note in order_notes(order))

    def test_issued_during_an_outage_it_is_sent_then_canceled(
        self, django_capture_on_commit_callbacks
    ):
        order = cod_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )
            invoice.refresh_from_db()
            assert invoice.cancel_requested_at is not None
            # Its registration queues the cancel at once.
            untouched_for_a_while(invoice)
            with django_capture_on_commit_callbacks(execute=True):
                retry_receipts_with_mydata()

        invoice.refresh_from_db()
        [sent] = aade.receipts
        # The parcel never left: no loss-of-connection indication.
        assert sent.transmission_failure is None
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []

    def test_a_store_that_does_not_issue_through_the_platform_is_untouched(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade():
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
        with mydata_enabled(ready=False), FakeAade() as aade:
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )

        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert aade.cancelled == []


@pytest.mark.usefixtures("dispatch_point")
class TestARefusedReceiptOfACanceledOrder:
    def test_it_is_set_aside_and_canceled_once_staff_correct_it(
        self, django_capture_on_commit_callbacks
    ):
        """Never registered, never handed out: set aside like any other,
        staff are told to correct it, and once it is registered it is
        canceled in myDATA, with no credit."""
        refusal = (
            b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
            b"<index>1</index><statusCode>ValidationError</statusCode>"
            b"<errors><error><message>bad</message><code>101</code>"
            b"</error></errors></response></ResponseDoc>"
        )
        order = cod_order()
        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=refusal,
            ),
        ):
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )
        assert invoice.mydata_status == MyDataStatus.REJECTED

        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )
            invoice.refresh_from_db()
            assert invoice.cancel_requested_at is not None
            assert any("Correct it" in note for note in order_notes(order))
            # Staff correct it and send it again.
            with django_capture_on_commit_callbacks(execute=True):
                send_invoice_to_mydata(order.id)

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []


@pytest.mark.usefixtures("dispatch_point")
class TestWhatAadesSandboxSaid:
    """#760 sent to AADE's myDATA sandbox (2026-11-20)."""

    def test_a_cancel_aade_cannot_see_yet_is_retried_not_credited(
        self, django_capture_on_commit_callbacks
    ):
        """A CancelInvoice sent within a second of the registration was
        answered 301 ("not found"); seconds later it went through. Read as
        a refusal it would credit a receipt that is to be canceled."""
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                return_value=True,
            )
            with (
                patch(
                    "order.accounting.mydata.client.MyDataClient."
                    "cancel_invoice",
                    return_value=_NOT_FOUND,
                ),
                pytest.raises(MyDataTransportError),
            ):
                settle_canceled_receipt(order.id)

            invoice.refresh_from_db()
            assert invoice.cancel_requested_at is not None
            assert aade.credits == []
            with django_capture_on_commit_callbacks(execute=True):
                assert settle_canceled_receipt(order.id) == "canceled"

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.credits == []

    def test_a_cancel_aade_never_finds_is_refused_noted_and_credited(
        self, django_capture_on_commit_callbacks
    ):
        """Past MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES of the registration a
        301 is no lag: AADE does not hold the MARK for the credentials
        asking (a VAT or credentials change). Retried, it would hold the
        receipt with nothing recorded, every sweep, for good."""
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            _past_the_retry_window(invoice)
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                return_value=True,
            )
            with (
                patch(
                    "order.accounting.mydata.client.MyDataClient."
                    "cancel_invoice",
                    return_value=_NOT_FOUND,
                ) as cancel,
                django_capture_on_commit_callbacks(execute=True),
            ):
                assert settle_canceled_receipt(order.id) == "credited"

        invoice.refresh_from_db()
        assert cancel.call_count == 1
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert invoice.mydata_error_code == ERROR_MARK_NOT_FOUND
        assert len(aade.credits) == 1
        assert any(
            "refused to cancel it: 301" in note for note in order_notes(order)
        )

    def test_a_store_without_its_name_and_address_gets_a_build_refusal(
        self, django_capture_on_commit_callbacks
    ):
        """AADE requires the issuer's name and address on a movement
        document (error 204): without them nothing is sent, and staff are
        told (a BUILD refusal)."""

        Setting.objects.filter(name="INVOICE_SELLER_NAME").update(
            value_string=""
        )
        with mydata_enabled(), FakeAade() as aade:
            invoice = issue_receipt_of(
                acs_order(), django_capture_on_commit_callbacks
            )

        assert aade.sent == []
        assert invoice.mydata_status == MyDataStatus.REJECTED
        assert invoice.mydata_error_code == "BUILD"

    def test_a_dispatch_point_without_its_number_is_not_set(self):
        """It is also the issuer's address, whose number AADE requires
        (error 204): until it is set the receipt stays plain, at SHIPPED,
        and the dashboard asks for it."""

        Setting.objects.filter(name="MYDATA_LOADING_NUMBER").update(
            value_string=""
        )

        assert loading_address() is None
        assert not receipt_issuable(acs_order())

    def test_a_buyer_address_without_its_number_gets_a_build_refusal(
        self, django_capture_on_commit_callbacks
    ):
        """AADE requires the counterpart's street number (error 204)."""
        order = acs_order()
        type(order).objects.filter(pk=order.pk).update(street_number="")
        order.refresh_from_db()

        with mydata_enabled(), FakeAade() as aade:
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )

        assert aade.sent == []
        assert invoice.mydata_error_code == "BUILD"


@pytest.mark.usefixtures("dispatch_point")
class TestAReceiptMyDataCannotSee:
    """AADE answers the cancel with 301 long after the registration and
    does not list the receipt either: the store's current credentials do
    not reach it (a VAT or credentials change, sandbox against
    production). It may be registered, or canceled, under others, so it
    is held for staff: never credited on its own, never asked again."""

    def _held(self, django_capture_on_commit_callbacks):
        order, invoice = registered_cod_receipt(
            django_capture_on_commit_callbacks
        )
        _past_the_retry_window(invoice)
        staff_cancel(
            order,
            django_capture_on_commit_callbacks,
            settle=False,
            return_value=True,
        )
        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                return_value=_NOT_FOUND,
            ) as cancel,
            listing_patch(return_value=listing()),
        ):
            assert settle_canceled_receipt(order.id) == "held_for_staff"
            assert settle_canceled_receipt(order.id) == "held_for_staff"
        assert cancel.call_count == 1
        invoice.refresh_from_db()
        return order, invoice

    def test_it_is_held_for_staff_with_one_note_and_leaves_the_sweep(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = self._held(django_capture_on_commit_callbacks)
            untouched_for_a_while(invoice)
            with patch.object(settle_canceled_receipt, "apply_async") as queued:
                assert retry_receipts_with_mydata() == 0

        queued.assert_not_called()
        invoice.refresh_from_db()
        assert invoice.cancel_held_for_staff_at is not None
        assert invoice.cancel_requested_at is not None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert aade.cancelled == []
        assert aade.credits == []
        [note] = _out_of_sight(order)
        # It names the two actions as staff see them on the order.
        with translation.override("en"):
            for name in (
                "cancel_mydata_invoice_now",
                "issue_credit_documents_now",
            ):
                label = getattr(OrderAdmin, name).short_description
                assert f'"{label}"' in note

    def test_a_listing_that_does_not_answer_is_retried_not_held(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            _past_the_retry_window(invoice)
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                return_value=True,
            )
            with patch(
                "order.accounting.mydata.client.MyDataClient.cancel_invoice",
                return_value=_NOT_FOUND,
            ):
                with (
                    listing_patch(side_effect=MyDataTransportError("timeout")),
                    pytest.raises(MyDataTransportError),
                ):
                    settle_canceled_receipt(order.id)
                invoice.refresh_from_db()
                assert invoice.cancel_held_for_staff_at is None
                assert _out_of_sight(order) == []
                untouched_for_a_while(invoice)
                with patch.object(
                    settle_canceled_receipt, "apply_async"
                ) as queued:
                    assert retry_receipts_with_mydata() == 1
                queued.assert_called_once()
                assert queued.call_args.kwargs["args"] == [order.id]

                with listing_patch(return_value=listing()):
                    assert settle_canceled_receipt(order.id) == (
                        "held_for_staff"
                    )

        assert aade.credits == []
        assert len(_out_of_sight(order)) == 1

    def test_staff_cancel_it_in_mydata(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = self._held(django_capture_on_commit_callbacks)
            with django_capture_on_commit_callbacks(execute=True):
                OrderAdmin(Order, AdminSite()).cancel_mydata_invoice_now(
                    # The confirmation dialog's POST.
                    _admin_request(shows=order),
                    object_id=order.pk,
                )

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []

    def test_staff_issue_its_credit_documents(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = self._held(django_capture_on_commit_callbacks)
            with django_capture_on_commit_callbacks(execute=True):
                OrderAdmin(Order, AdminSite()).issue_credit_documents_now(
                    _admin_request(shows=order), object_id=order.pk
                )

        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert aade.cancelled == []
        assert len(aade.credits) == 1
        assert any("staff issued its credit" in n for n in order_notes(order))
