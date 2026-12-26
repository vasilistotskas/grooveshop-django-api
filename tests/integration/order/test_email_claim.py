"""An order's email is sent once, and not lost with the task that sent it.

Every case runs for each of the six emails (``EMAILS``). The mark is what the
order, or the refund, records of the email: nobody (absent), the id of the
task that is sending it, or sent.

==============================================  ==========  ===================
What happens                                    Mails sent  The mark after it
==============================================  ==========  ===================
Sent                                            1           sent
A failure a retry can fix                       0           the task's
... and its retry                               1           sent
Every try failed                                0           nobody's
Refused for good, then asked again              0, then 1   nobody's, then sent
The retry could not be queued                   0           nobody's
The address is suppressed, then lifted          0, then 1   nobody's, then sent
No address, then one                            0, then 1   nobody's, then sent
The store turned the email off                  0           sent
Killed before the send, delivered again         1           sent
Killed after the send was logged, again         1           sent
Killed as the mail server took it, again        2           sent
Another task is sending it                      0           the other task's
A retry that never took it, sent by another     1           sent
A last try that never took it, same             1           sent
The history note fails after the send           1           sent
The mark cannot be written, once                1           sent
The mark cannot be written, twice               1           the task's
Marked by the previous release                  0           sent
... and the retry of a task it had started      1           sent (the
                                                            confirmation: 0)
==============================================  ==========  ===================

"Killed as the mail server took it" is the one case that sends twice, chosen
over the one that sends nothing: nothing records whether the message left.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from functools import partial
from smtplib import SMTPRecipientsRefused
from typing import Any
from unittest.mock import patch

import pytest
from celery.exceptions import Reject, Retry
from django.core import mail
from django.core.files.base import ContentFile
from django.db import OperationalError, connection, transaction
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from djmoney.money import Money
from factory.django import mute_signals

from emails.models import EmailLog, EmailSuppression, EmailSwitch
from emails.optout import address_hash
from order.communications.email_claim import (
    MARKS_NAME_THEIR_TASK,
    NOTE_OF_EMAIL,
    SENT,
    ConfirmationMark,
    EmailClaim,
    EmailMark,
    OrderMark,
    RefundMark,
)
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.factories.payment_transaction import RefundTransactionFactory
from order.lifecycle.confirmation import CONFIRMATION_EMAIL_SENT_AT_KEY
from order.models import Order, OrderHistory, RefundNotification
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import status_update_reservation_key
from order.models.retail_credit import CreditReason, RetailCredit
from order.privacy import erase_orders
from order.tasks.credit_receipts import credit_email_mark, send_credit_email
from order.tasks.email import (
    send_order_confirmation_email,
    send_order_status_update_email,
    send_refund_confirmation_email,
)
from order.tasks.receipts import INVOICE_EMAIL_SENT_FLAG, send_invoice_email
from order.tasks.shipping_email import (
    SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG,
    send_shipping_notification_email,
)
from tests.utils.concurrency import in_thread
from tests.utils.store_settings import switch_store_settings

ADDRESS = "customer@example.com"
CORRECTED = "right@example.com"
TASK = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"

_TRANSPORT = "emails.transport.EmailMultiAlternatives.send"
_CLAIM = "order.communications.email_claim.EmailClaim"


@dataclass(frozen=True)
class Email:
    """One order email that is due, and the mark on it."""

    order: Order
    task: Any
    args: list[Any]
    mark: EmailMark

    def state(self) -> object:
        return self.mark.read(Order.objects.get(pk=self.order.pk))

    def set_state(self, state: Any) -> None:
        self.mark.write(Order.objects.get(pk=self.order.pk), state)

    def run(self, task_id: str = TASK, *, retries: int = 0, **options: Any):
        """One try of the task, as a worker is handed it. A retry carries the
        header this release queues it with."""
        if retries:
            options.setdefault("headers", {MARKS_NAME_THEIR_TASK: True})
        return self.task.apply(
            args=self.args,
            task_id=task_id,
            retries=retries,
            throw=True,
            **options,
        ).result

    def notes(self) -> int:
        return sum(
            "email" in row.new_value["note"]
            for row in OrderHistory.objects.filter(
                order=self.order, change_type="NOTE"
            )
        )


def _order(**fields: Any) -> Order:
    fields = {
        "status": OrderStatus.DELIVERED,
        "payment_status": PaymentStatus.COMPLETED,
        "language_code": "en",
        "email": ADDRESS,
        "metadata": {},
        **fields,
    }
    with mute_signals(post_save):
        return OrderFactory(num_order_items=0, user=None, **fields)


def _confirmation() -> Email:
    order = _order(
        status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
    )
    return Email(
        order,
        send_order_confirmation_email,
        [order.pk],
        ConfirmationMark(order.pk),
    )


def _status() -> Email:
    order = _order()
    return Email(
        order,
        send_order_status_update_email,
        [order.pk, OrderStatus.DELIVERED.value],
        OrderMark(
            status_update_reservation_key(order.pk, OrderStatus.DELIVERED),
            pk=order.pk,
        ),
    )


def _shipping() -> Email:
    order = _order(
        status=OrderStatus.SHIPPED,
        tracking_number="TRK-1",
        shipping_carrier="ELTA",
    )
    return Email(
        order,
        send_shipping_notification_email,
        [order.pk],
        OrderMark(SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG, pk=order.pk),
    )


def _refund() -> Email:
    order = _order()
    refund = RefundTransactionFactory(
        order=order,
        amount=Money("10.00", "EUR"),
        charge__amount=Money("50.00", "EUR"),
    )
    return Email(
        order,
        send_refund_confirmation_email,
        [refund.pk],
        RefundMark(refund.pk),
    )


def _registered_receipt(order: Order) -> Invoice:
    switch_store_settings(MYDATA_ENABLED=True)
    invoice = Invoice.objects.create(
        order=order,
        invoice_number="INV-2026-000001",
        issue_date=date(2026, 3, 15),
        mydata_status=MyDataStatus.CONFIRMED,
        mydata_mark=400000000000001,
    )
    invoice.document_file.save("receipt.pdf", ContentFile(b"%PDF-1.4"))
    return invoice


def _receipt() -> Email:
    order = _order(status=OrderStatus.SHIPPED)
    _registered_receipt(order)
    return Email(
        order,
        send_invoice_email,
        [order.pk],
        OrderMark(INVOICE_EMAIL_SENT_FLAG, pk=order.pk),
    )


def _credit() -> Email:
    order = _order(status=OrderStatus.SHIPPED)
    credit = RetailCredit.objects.create(
        order=order,
        invoice=_registered_receipt(order),
        reason=CreditReason.SETTLEMENT,
        credit_number="CRD-2026-000001",
        issue_date=date(2026, 3, 20),
        mydata_mark=400000000000002,
    )
    credit.document_file.save("credit.pdf", ContentFile(b"%PDF-1.4"))
    return Email(
        order,
        send_credit_email,
        [credit.pk],
        credit_email_mark(credit.pk),
    )


EMAILS: dict[str, Callable[[], Email]] = {
    "confirmation": _confirmation,
    "status": _status,
    "shipping": _shipping,
    "refund": _refund,
    "receipt": _receipt,
    "credit": _credit,
}


@pytest.fixture(autouse=True)
def _pdf():
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-1.4",
    ):
        yield


@pytest.fixture(params=EMAILS)
def email(request, db) -> Email:
    made = EMAILS[request.param]()
    mail.outbox.clear()
    EmailLog.objects.all().delete()
    OrderHistory.objects.filter(order=made.order).delete()
    return made


def _sent_to() -> list[str]:
    return [address for message in mail.outbox for address in message.to]


def _refusal() -> SMTPRecipientsRefused:
    return SMTPRecipientsRefused({ADDRESS: (550, b"no such mailbox")})


def _fails(email: Email, error: Exception, raised: Any, **options: Any):
    with (
        patch(_TRANSPORT, side_effect=error),
        pytest.raises(raised) as caught,
    ):
        email.run(**options)
    return caught.value


class TestOneTask:
    def test_sent(self, email):
        assert email.run() is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT
        assert email.notes() == 1

    def test_a_failure_a_retry_can_fix_keeps_the_mark_and_the_retry_sends(
        self, email
    ):
        retry = _fails(email, OSError("relay down"), Retry)

        assert _sent_to() == []
        assert email.state() == TASK

        assert retry.sig.apply(throw=True).result is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT
        assert email.notes() == 1

    def test_every_try_failed(self, email):
        email.set_state(TASK)

        with patch(_TRANSPORT, side_effect=OSError("relay down")):
            assert email.run(retries=3) is False

        assert email.state() is None

    def test_refused_for_good_and_asked_again_at_the_right_address(self, email):
        _fails(email, _refusal(), SMTPRecipientsRefused)

        assert email.state() is None

        Order.objects.filter(pk=email.order.pk).update(email=CORRECTED)
        assert email.run(OTHER) is True

        assert _sent_to() == [CORRECTED]
        assert email.state() is SENT

    def test_a_retry_that_could_not_be_queued(self, email):
        """Celery turns the failed publish into a ``Reject`` that drops the
        message: no try follows this one."""
        with (
            patch(_TRANSPORT, side_effect=OSError("relay down")),
            patch(
                "celery.app.task.Task.retry",
                side_effect=Reject(OSError("broker"), requeue=False),
            ) as queued,
        ):
            email.task.apply(args=email.args, task_id=TASK)

        queued.assert_called_once()
        assert email.state() is None

    def test_a_suppressed_address(self, email):
        hold = EmailSuppression.objects.create(
            address_hash=address_hash(ADDRESS),
            reason=EmailSuppression.Reason.HARD_BOUNCE,
            scope=EmailSuppression.Scope.ALL,
        )

        assert email.run() is True
        assert _sent_to() == []
        assert email.state() is None

        hold.delete()
        assert email.run(OTHER) is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT

    def test_an_order_without_an_address(self, email):
        Order.objects.filter(pk=email.order.pk).update(email="")

        assert email.run() is True
        assert _sent_to() == []
        assert email.state() is None

        Order.objects.filter(pk=email.order.pk).update(email=CORRECTED)
        assert email.run(OTHER) is True

        assert _sent_to() == [CORRECTED]
        assert email.state() is SENT

    def test_no_lock_is_taken_through_a_join(self, email):
        """A join locks the joined rows too, in an order of its own
        (``shipping.locks``)."""
        with CaptureQueriesContext(connection) as captured:
            email.run()

        locks = [
            query["sql"]
            for query in captured.captured_queries
            if "FOR UPDATE" in query["sql"]
        ]
        # A refund's row is locked by ``update_or_create``, after its order.
        assert 'FROM "order_order"' in locks[0]
        assert [sql for sql in locks if " JOIN " in sql] == []

    def test_a_mark_that_cannot_be_given_back_is_tried_once_more(self, email):
        give_back = EmailClaim._give_back
        tries = [OperationalError("canceling statement"), None]

        def fail_once(claim: EmailClaim, unsent: str | None) -> None:
            if (error := tries.pop(0)) is not None:
                raise error
            give_back(claim, unsent)

        with patch(f"{_CLAIM}._give_back", fail_once):
            _fails(email, _refusal(), SMTPRecipientsRefused)

        assert tries == []
        assert email.state() is None

    def test_a_mark_that_cannot_be_written_twice(self, email):
        """No later task sends it again: the customer has it."""
        with patch(
            f"{_CLAIM}._mark_sent",
            side_effect=OperationalError("canceling statement"),
        ) as write:
            assert email.run() is True

        assert write.call_count == 2
        assert email.state() == TASK
        assert email.run(OTHER) is True
        assert _sent_to() == [ADDRESS]

    def test_the_note_failing_after_the_send_does_not_send_again(self, email):
        with patch.object(
            OrderHistory, "log_note", side_effect=RuntimeError("db")
        ):
            assert email.run() is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT


class TestTheOrderChangesMeanwhile:
    """Between the task's first look at the order and its last."""

    @staticmethod
    def _before(step: str, change: Callable[[], object]):
        original = getattr(EmailClaim, step)

        def changed_first(claim: EmailClaim, *args: Any) -> Any:
            change()
            return original(claim, *args)

        return patch.object(EmailClaim, step, changed_first)

    @pytest.mark.parametrize(
        "email", [name for name in EMAILS if name != "receipt"], indirect=True
    )
    def test_it_goes_to_the_address_the_claim_found(self, email):
        """The receipt's task holds the order's lock from its first look."""

        def correct() -> None:
            Order.objects.filter(pk=email.order.pk).update(email=CORRECTED)

        with self._before("take", correct):
            email.run()

        assert _sent_to() == [CORRECTED]

    def test_a_correction_after_the_claim_is_not_what_was_judged(self, email):
        take = EmailClaim.take

        def corrected_after(claim: EmailClaim) -> Order | None:
            order = take(claim)
            Order.objects.filter(pk=email.order.pk).update(email=CORRECTED)
            return order

        with patch.object(EmailClaim, "take", corrected_after):
            email.run()

        assert _sent_to() == [ADDRESS]

    @pytest.mark.parametrize(
        ("step", "outcome"), [("_mark_sent", "sent"), ("_give_back", "failed")]
    )
    def test_no_line_brings_an_erased_address_back(self, email, step, outcome):
        def erase() -> None:
            erase_orders(
                [email.order.pk], placeholder_email="deleted@deleted.invalid"
            )

        with self._before(step, erase):
            if outcome == "sent":
                email.run()
            else:
                _fails(email, _refusal(), SMTPRecipientsRefused)

        [line] = OrderHistory.objects.filter(
            order=email.order, new_value__has_key=NOTE_OF_EMAIL
        ).values_list("new_value", flat=True)
        assert (line["status"], line["to"]) == (outcome, "[deleted]")
        assert ADDRESS not in line["note"]


class TestTheStoreTurnedItOff:
    def test_a_status_email_is_not_asked_for_again(self, db):
        email = _status()
        EmailSwitch.objects.create(type_key="order.delivered")

        assert email.run() is True

        assert _sent_to() == []
        assert email.state() is SENT

    def test_a_confirmation_is_never_recorded_as_sent(self, db):
        """``confirmation_email_sent_at`` is the backfill's evidence that the
        customer was told (``backfill_confirmed_at``)."""
        email = _confirmation()

        with patch("emails.gates.FeatureGate.is_open", return_value=False):
            assert email.run() is True

        assert _sent_to() == []
        assert Order.objects.get(pk=email.order.pk).metadata == {}


class TestAKilledWorker:
    """The broker hands the same message over again, under the same id and
    as a first try."""

    @staticmethod
    def _killed_at(email: Email, step: str) -> None:
        with patch(step, side_effect=SystemExit), pytest.raises(SystemExit):
            email.run()
        assert email.state() == TASK

    def test_before_the_send(self, email):
        self._killed_at(email, _TRANSPORT)

        assert email.run() is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT
        assert email.notes() == 1

    def test_after_the_send_was_logged(self, email):
        self._killed_at(email, f"{_CLAIM}.settle")
        assert _sent_to() == [ADDRESS]

        assert email.run() is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT
        assert email.notes() == 1

    def test_as_the_mail_server_took_it(self, email):
        """Nothing says whether the message left, so it is sent again."""
        self._killed_at(email, "emails.log.mark_sent")
        assert _sent_to() == [ADDRESS]

        assert email.run() is True

        assert _sent_to() == [ADDRESS, ADDRESS]
        assert email.state() is SENT
        assert email.notes() == 1


class TestAnotherTask:
    def test_while_one_is_sending_the_other_stands_down(self, email):
        email.set_state(OTHER)

        for retries in (0, 1, 3):
            assert email.run(retries=retries) is True

        assert _sent_to() == []
        assert email.state() == OTHER

    def test_a_retry_that_never_took_it_does_not_send_again(self, email):
        retry = self._fails_before_the_mark(email, Retry)
        assert email.state() is None
        assert email.run(OTHER) is True

        assert retry.sig.apply(throw=True).result is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT

    def test_a_last_try_that_never_took_it_leaves_the_mark(self, email):
        assert email.run(OTHER) is True

        with self._no_database():
            assert email.run(retries=3) is False

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT

    def _no_database(self):
        return patch(
            f"{_CLAIM}.take",
            side_effect=OperationalError("the connection is gone"),
        )

    def _fails_before_the_mark(self, email: Email, raised: Any) -> Any:
        with self._no_database(), pytest.raises(raised) as caught:
            email.run()
        return caught.value


#: The release before marked a confirmation only once it was sent.
_MARKED_AS_TAKEN = pytest.mark.parametrize(
    "email", [name for name in EMAILS if name != "confirmation"], indirect=True
)


class TestTheReleaseBefore:
    """It wrote the same ``True`` (a refund's row without a task) as it took
    the email, and checked it on a first try only."""

    def test_its_mark_counts_as_sent(self, email):
        email.set_state(SENT)

        assert email.run() is True

        assert _sent_to() == []
        assert email.state() is SENT

    def test_a_retry_of_this_release_stands_down_too(self, email):
        retry = TestAnotherTask()._fails_before_the_mark(email, Retry)
        email.set_state(SENT)

        assert retry.sig.apply(throw=True).result is True

        assert _sent_to() == []

    @_MARKED_AS_TAKEN
    def test_a_retry_it_queued_goes_on(self, email):
        """Its mark is that task's own: standing down would lose every email
        that was waiting for a retry as the release went out."""
        email.set_state(SENT)

        assert email.run(retries=1, headers=None) is True

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT

    @_MARKED_AS_TAKEN
    def test_a_retry_it_queued_gives_up(self, email):
        email.set_state(SENT)

        with patch(_TRANSPORT, side_effect=OSError("relay down")):
            assert email.run(retries=3, headers=None) is False

        assert email.state() is None

    def test_a_retry_it_queued_of_a_sent_confirmation_stands_down(self, db):
        """That one it marked only once it was sent."""
        email = _confirmation()
        mail.outbox.clear()
        email.set_state(SENT)

        assert email.run(retries=1, headers=None) is True

        assert _sent_to() == []
        assert email.state() is SENT

    def test_its_marks_are_the_ones_read(self, db):
        """The stored forms themselves, written as that release wrote them."""
        order = _order(
            metadata={"shipping_notification_email_sent": True},
        )
        refund = RefundTransactionFactory(
            order=order,
            amount=Money("10.00", "EUR"),
            charge__amount=Money("50.00", "EUR"),
        )
        RefundNotification.objects.create(refund=refund)

        assert (
            OrderMark(SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG, pk=order.pk).read(
                order
            )
            is SENT
        )
        assert RefundMark(refund.pk).read(order) is SENT

    def test_it_stands_down_before_a_mark_of_this_one(self, db):
        """It asks whether the key holds anything."""
        email = _status()
        email.set_state(TASK)

        metadata = Order.objects.get(pk=email.order.pk).metadata

        assert metadata["status_update_email_sent_DELIVERED"] == TASK

    def test_it_does_not_read_a_taken_confirmation_as_sent(self, db):
        email = _confirmation()
        email.set_state(TASK)

        metadata = Order.objects.get(pk=email.order.pk).metadata

        assert CONFIRMATION_EMAIL_SENT_AT_KEY not in metadata


class TestAtTheSameMoment:
    """Real commits on separate connections."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("outcome", ["sent", "failed"])
    def test_the_line_is_there_as_the_email_is_free_again(self, outcome):
        """A send that starts after this one ends writes its line after this
        one's: nobody sees the email free before the line is written."""
        email = EMAILS["status"]()
        seen: list[Any] = []
        failures: list[BaseException] = []
        log_note = OrderHistory.log_note

        def look_as_it_is_written(*args: Any, **details: Any) -> Any:
            in_thread(lambda: seen.append(email.state()), failures).finish(10)
            return log_note(*args, **details)

        with patch.object(OrderHistory, "log_note", look_as_it_is_written):
            if outcome == "sent":
                email.run()
            else:
                _fails(email, _refusal(), SMTPRecipientsRefused)

        assert failures == []
        assert seen == [TASK]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("name", EMAILS)
    @pytest.mark.parametrize("outcome", ["sent", "failed"])
    def test_the_connection_breaks_as_the_line_is_written(self, name, outcome):
        """The mark is rolled back with the line, and both are written on the
        second try."""
        email = EMAILS[name]()
        mail.outbox.clear()
        OrderHistory.objects.filter(order=email.order).delete()
        broken: list[int] = []
        failures: list[BaseException] = []
        log_note = OrderHistory.log_note

        def end_the_session(pid: int) -> None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])

        def broken_once(*args: Any, **details: Any) -> Any:
            if not broken:
                broken.append(connection.connection.info.backend_pid)
                in_thread(partial(end_the_session, broken[0]), failures).finish(
                    10
                )
            return log_note(*args, **details)

        with patch.object(OrderHistory, "log_note", broken_once):
            if outcome == "sent":
                assert email.run() is True
            else:
                _fails(email, _refusal(), SMTPRecipientsRefused)

        assert (len(broken), failures) == (1, [])
        assert [
            row.new_value["status"]
            for row in OrderHistory.objects.filter(
                order=email.order, new_value__has_key=NOTE_OF_EMAIL
            )
        ] == [outcome]
        assert email.state() is (SENT if outcome == "sent" else None)

        assert email.run(OTHER) is True
        assert _sent_to() == [ADDRESS]

    @staticmethod
    def _run_together(email: Email, task_ids: list[str]) -> list[Any]:
        barrier = threading.Barrier(len(task_ids))
        outcomes: list[Any] = []

        def work(task_id: str) -> None:
            connection.close()
            barrier.wait()
            try:
                outcomes.append(email.run(task_id))
            except Exception as error:  # compared below
                outcomes.append(error)
            finally:
                connection.close()

        threads = [
            threading.Thread(target=partial(work, task_id))
            for task_id in task_ids
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return outcomes

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("name", ["status", "refund", "confirmation"])
    @pytest.mark.parametrize(
        "task_ids",
        [[TASK, OTHER], [TASK, TASK]],
        ids=["two tasks", "two copies of one task"],
    )
    def test_one_email_and_one_note(self, name, task_ids):
        email = EMAILS[name]()
        mail.outbox.clear()
        OrderHistory.objects.filter(order=email.order).delete()

        assert self._run_together(email, task_ids) == [True, True]

        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT
        assert email.notes() == 1

    @pytest.mark.django_db(transaction=True)
    def test_the_wait_for_the_orders_lock_running_out_once(self):
        """The email left while something else held the order for longer than
        a statement may wait."""
        email = _status()
        mail.outbox.clear()
        holds, let_go, gone = (threading.Event() for _ in range(3))

        def hold_the_order() -> None:
            connection.close()
            try:
                with transaction.atomic():
                    Order.objects.select_for_update().get(pk=email.order.pk)
                    holds.set()
                    let_go.wait(20)
            finally:
                connection.close()
                gone.set()

        holder = threading.Thread(target=hold_the_order)
        mark_sent = EmailClaim._mark_sent
        failures: list[Exception] = []

        def write(claim: EmailClaim, said: Callable[[str], str]) -> bool:
            if not failures:
                holder.start()
                assert holds.wait(10)
            try:
                return mark_sent(claim, said)
            except OperationalError as error:
                failures.append(error)
                let_go.set()
                assert gone.wait(10)
                raise

        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = '500ms'")
        try:
            with patch(f"{_CLAIM}._mark_sent", write):
                assert email.run() is True
        finally:
            let_go.set()
            holder.join()
            connection.close()

        assert len(failures) == 1
        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT
        assert email.notes() == 1

    @pytest.mark.django_db(transaction=True)
    def test_a_parcel_that_leaves_as_its_receipt_is_judged(self):
        """The receipt waits for its parcel. The parcel's own task must not
        find the email still held by the one that is about to give it back."""
        email = _receipt()
        mail.outbox.clear()
        Invoice.objects.filter(order=email.order).update(
            movement={"dispatch_date": "2026-03-15"}
        )
        Order.objects.filter(pk=email.order.pk).update(
            status=OrderStatus.PROCESSING, shipped_at=None
        )
        is_deliverable = Invoice.is_deliverable
        shipped = threading.Event()
        blocked: list[bool] = []

        def ship() -> None:
            connection.close()
            try:
                with transaction.atomic():
                    Order.objects.select_for_update().get(pk=email.order.pk)
                    Order.objects.filter(pk=email.order.pk).update(
                        status=OrderStatus.SHIPPED, shipped_at=timezone.now()
                    )
                email.run(OTHER)
            finally:
                shipped.set()
                connection.close()

        shipper = threading.Thread(target=ship)

        def judge_as_the_parcel_leaves(invoice: Invoice) -> bool:
            due = is_deliverable(invoice)
            if not blocked:
                blocked.append(True)
                shipper.start()
                blocked[0] = not shipped.wait(1.5)
            return due

        with patch.object(
            Invoice, "is_deliverable", judge_as_the_parcel_leaves
        ):
            assert email.run() is False
            shipper.join()

        assert blocked == [True]
        assert _sent_to() == [ADDRESS]
        assert email.state() is SENT
