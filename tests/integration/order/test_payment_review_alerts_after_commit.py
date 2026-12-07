"""The payment-after-cancel and payment-mismatch alerts leave the settlement
transaction (#930).

``record_payment_after_cancel`` and ``flag_payment_mismatch`` run inside the
payment handler's transaction, which holds the cart and order row locks. They
used to send the ops mail there: the transport's latency held the locks, a
failed send was swallowed, and a rollback after the send undid the metadata
marker while the mail stayed sent, so the redelivery mailed again. Now the
service sends a signal and its receiver queues a task after the commit. The
task sends through the mail pipeline, which keys the delivery on the task id,
so copies of one task send once; a second dispatch for the same payment never
happens, because the settlement committed a marker a redelivery finds.
"""

from __future__ import annotations

import json
import smtplib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.core import mail
from django.db import connection, transaction
from djmoney.money import Money

from emails.models import EmailLog
from emails.status import Status
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.order import Order
from order.payments.payment_review import PaymentReviewService
from order.tasks.email import (
    alert_payment_after_cancel_task,
    alert_payment_mismatch_task,
)
from tests.utils.dispatch import apply_in
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)

pytestmark = pytest.mark.django_db

#: Where the service looks the mail transport up.
SEND_EMAIL = "order.payments.payment_review.send.send_email"

#: The schema the test runs in, which is what a dispatch pins.
CURRENT_STORE = SimpleNamespace(schema_name=connection.schema_name)

OBSERVED = Money(Decimal("40.00"), "EUR")
EXPECTED = Money(Decimal("45.50"), "EUR")


@dataclass(frozen=True)
class Alert:
    """One of the two alerts: how to raise it for a payment, the task that
    sends it and the mail it sends."""

    task: Any
    email_type: str
    settle: Callable[[Order, str], None]
    make_order: Callable[[], Any]


def _canceled_order() -> Any:
    return OrderFactory(
        status=OrderStatus.CANCELED,
        payment_status=PaymentStatus.CANCELED,
        num_order_items=0,
    )


def _pending_order() -> Any:
    return OrderFactory(
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
    )


ALERTS = {
    "payment_after_cancel": Alert(
        task=alert_payment_after_cancel_task,
        email_type="ops.payment_after_cancel",
        settle=lambda order, payment_id: (
            PaymentReviewService.record_payment_after_cancel(
                order, payment_id=payment_id, payment_method="stripe"
            )
        ),
        make_order=_canceled_order,
    ),
    "payment_mismatch": Alert(
        task=alert_payment_mismatch_task,
        email_type="ops.payment_mismatch",
        settle=lambda order, payment_id: (
            PaymentReviewService.flag_payment_mismatch(
                order,
                payment_id=payment_id,
                provider="Stripe",
                observed=OBSERVED,
                expected=EXPECTED,
            )
        ),
        make_order=_pending_order,
    ),
}


@pytest.fixture(params=ALERTS)
def alert(request) -> Alert:
    return ALERTS[request.param]


@pytest.fixture(autouse=True)
def _deferred_on_commit(monkeypatch):
    # The suite runs on_commit callbacks at once; these tests observe the
    # deferral, so they put Django's own back.
    monkeypatch.setattr(
        transaction,
        "on_commit",
        lambda func, using=None, robust=False: connection.on_commit(
            func, robust=robust
        ),
    )


def _payment_id() -> str:
    return f"pi_{uuid.uuid4().hex}"


def _settle_in_a_transaction(alert: Alert, order: Order, payment_id: str):
    """What a payment handler does: lock the order, run the service in a
    transaction."""
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        alert.settle(locked, payment_id)


def _run_task(alert: Alert, queued, task_id: str | None = None):
    """Run the queued task as a worker runs it, its arguments through JSON."""
    kwargs = json.loads(json.dumps(queued.call_args.kwargs["kwargs"]))
    return apply_in(
        CURRENT_STORE,
        alert.task,
        [],
        kwargs,
        task_id=task_id or str(uuid.uuid4()),
    )


class TestTheAlertWaitsForTheCommit:
    def test_a_rolled_back_settlement_mails_no_one_and_queues_nothing(
        self, alert, django_capture_on_commit_callbacks
    ):
        order = alert.make_order()
        payment_id = _payment_id()

        with (
            patch.object(alert.task, "apply_async") as queued,
            patch(SEND_EMAIL) as sent,
            django_capture_on_commit_callbacks(execute=True),
        ):
            for _delivery in range(2):
                with pytest.raises(RuntimeError), transaction.atomic():
                    locked = Order.objects.select_for_update().get(pk=order.pk)
                    alert.settle(locked, payment_id)
                    raise RuntimeError("the webhook failed after the handler")

        queued.assert_not_called()
        sent.assert_not_called()

    def test_nothing_is_sent_while_the_transaction_is_open(
        self, alert, django_capture_on_commit_callbacks
    ):
        order = alert.make_order()
        payment_id = _payment_id()

        with (
            patch.object(alert.task, "apply_async") as queued,
            patch(SEND_EMAIL) as sent,
        ):
            with django_capture_on_commit_callbacks(execute=True):
                with transaction.atomic():
                    locked = Order.objects.select_for_update().get(pk=order.pk)
                    alert.settle(locked, payment_id)
                    queued.assert_not_called()
                    sent.assert_not_called()
            # The commit queues the task; only the task sends.
            queued.assert_called_once()
        sent.assert_not_called()

    def test_a_committed_settlement_queues_one_task_that_sends_once(
        self, alert, django_capture_on_commit_callbacks
    ):
        order = alert.make_order()
        payment_id = _payment_id()

        with (
            patch.object(alert.task, "apply_async") as queued,
            django_capture_on_commit_callbacks(execute=True),
        ):
            _settle_in_a_transaction(alert, order, payment_id)
        queued.assert_called_once()
        assert queued.call_args.kwargs["kwargs"]["order_id"] == order.id
        assert queued.call_args.kwargs["kwargs"]["payment_id"] == payment_id

        with patch(SEND_EMAIL) as sent:
            assert _run_task(alert, queued).result is None

        sent.assert_called_once()
        email_type, message = sent.call_args.args
        assert email_type == alert.email_type
        assert message.order_id == order.id
        assert message.payment_id == payment_id

    def test_a_redelivery_after_the_commit_queues_nothing(
        self, alert, django_capture_on_commit_callbacks
    ):
        order = alert.make_order()
        payment_id = _payment_id()

        with (
            patch.object(alert.task, "apply_async") as queued,
            django_capture_on_commit_callbacks(execute=True),
        ):
            _settle_in_a_transaction(alert, order, payment_id)
            _settle_in_a_transaction(alert, order, payment_id)

        queued.assert_called_once()


class TestTheMismatchAmountsKeepTheirCurrency:
    def test_the_money_reaches_the_mail_as_money(
        self, django_capture_on_commit_callbacks
    ):
        alert = ALERTS["payment_mismatch"]
        order = alert.make_order()

        with (
            patch.object(alert.task, "apply_async") as queued,
            django_capture_on_commit_callbacks(execute=True),
        ):
            _settle_in_a_transaction(alert, order, _payment_id())
        with patch(SEND_EMAIL) as sent:
            _run_task(alert, queued)

        message = sent.call_args.args[1]
        assert message.provider == "Stripe"
        assert message.observed == OBSERVED
        assert message.expected == EXPECTED

    def test_a_text_amount_goes_as_it_is(
        self, django_capture_on_commit_callbacks
    ):
        order = _pending_order()

        with (
            patch.object(alert_payment_mismatch_task, "apply_async") as queued,
            django_capture_on_commit_callbacks(execute=True),
            transaction.atomic(),
        ):
            PaymentReviewService.flag_payment_mismatch(
                order,
                payment_id=_payment_id(),
                provider="Viva",
                observed="12 (no currency stated)",
                expected=EXPECTED,
            )
        with patch(SEND_EMAIL) as sent:
            _run_task(ALERTS["payment_mismatch"], queued)

        assert sent.call_args.args[1].observed == "12 (no currency stated)"


@pytest.fixture
def store():
    """A bound store with an inbox for its operators, and every gate open:
    the mail goes through the real ``send_email`` to the test outbox."""
    previous = bind_store_tenant(
        store_tenant("payment_alerts", default_locale="en")
    )
    mail.outbox.clear()
    with patch(
        "emails.recipients.store_operator_addresses",
        return_value=["owner@store.test"],
    ):
        yield
    unbind_store_tenant(previous)
    mail.outbox.clear()


@pytest.mark.usefixtures("store", "open_email_gates")
class TestCopiesOfTheTaskSendOnce:
    def _queue(self, alert, capture):
        order = alert.make_order()
        with (
            patch.object(alert.task, "apply_async") as queued,
            capture(execute=True),
        ):
            _settle_in_a_transaction(alert, order, _payment_id())
        mail.outbox.clear()
        return queued

    @staticmethod
    def _apply(alert, queued, task_id: str):
        kwargs = json.loads(json.dumps(queued.call_args.kwargs["kwargs"]))
        return alert.task.apply(kwargs=kwargs, task_id=task_id, throw=True)

    def test_copies_of_one_task_send_once(
        self, alert, django_capture_on_commit_callbacks
    ):
        queued = self._queue(alert, django_capture_on_commit_callbacks)

        self._apply(alert, queued, "one-dispatch")
        assert len(mail.outbox) == 1, "the task mailed nobody: no proof"
        self._apply(alert, queued, "one-dispatch")

        assert len(mail.outbox) == 1
        [row] = EmailLog.objects.filter(type_key=alert.email_type)
        assert row.status == Status.SENT

        # Another id is a new dispatch, so the one-dispatch result above is
        # the task id's doing, not a guard of the task's own.
        self._apply(alert, queued, "another-dispatch")
        assert len(mail.outbox) == 2

    def test_a_failed_send_is_retried_and_the_retry_sends(
        self, alert, django_capture_on_commit_callbacks
    ):
        queued = self._queue(alert, django_capture_on_commit_callbacks)

        with (
            patch(
                SEND_EMAIL,
                side_effect=smtplib.SMTPServerDisconnected("gone"),
            ),
            pytest.raises(Retry),
        ):
            _run_task(alert, queued, task_id="one-dispatch")
        with patch(SEND_EMAIL) as sent:
            _run_task(alert, queued, task_id="one-dispatch")

        sent.assert_called_once()
