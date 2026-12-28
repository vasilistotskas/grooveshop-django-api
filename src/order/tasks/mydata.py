"""Sending the store's documents to AADE myDATA, and canceling them.

A receipt, a credit document and a return receipt are all sent through
``submit_document_to_mydata``, and canceled through
``cancel_registered_document``; the sweep
(``retry_receipts_with_mydata``) takes up whatever AADE did not answer.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, assert_never

from django.conf import settings
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from core.utils.i18n import store_language
from order.accounting import (
    cancel_claim,
    mydata,
    open_cancel,
    return_documents,
)
from order.accounting.invoicing import generate_invoice
from order.accounting.movement import sends_without_an_answer
from order.accounting.mydata import (
    MyDataAuthError,
    MyDataDocumentInForce,
    MyDataDuplicateError,
    MyDataError,
    MyDataNotListedError,
    MyDataReceiptCanceling,
    MyDataSendInFlight,
    MyDataTransportError,
    MyDataValidationError,
    submit_document,
)
from order.accounting.mydata import config as mydata_config
from order.accounting.mydata import lookup as mydata_lookup
from order.accounting.mydata.types import (
    ERROR_ALREADY_CANCELED,
    ERROR_DUPLICATE_UID,
    ERROR_ISSUE_DATE_NOT_TODAY,
    ERROR_PICKUP_POINT_UNKNOWN,
    ERROR_RECEIPT_CANCELED,
    Canceled,
    CancelNotKnown,
    MarkLookup,
    NotCanceled,
)
from order.accounting.receipt_rules import left_to_document
from order.models import Order, OrderHistory, RetailCredit
from order.models.invoice import Invoice, MyDataStatus, held_by_aade_q
from order.models.return_receipt import ReturnReceipt
from order.tasks import credit_receipts as credit_tasks
from order.tasks import receipts as receipt_tasks
from order.tasks import returns as return_tasks
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)

#: The refusals the sweep sends again by itself, so staff are told of each
#: once and not at every try.
_SENT_AGAIN_BY_THE_SWEEP = frozenset(
    {ERROR_PICKUP_POINT_UNKNOWN, ERROR_ISSUE_DATE_NOT_TODAY}
)


def submit_document_to_mydata(task, order: Order, document):
    """Send ``document`` (a receipt, a credit or a return receipt) to AADE
    and say what became of it: the parsed row once it is registered,
    ``None`` otherwise.

    A transport failure retries with the SAME uid (AADE dedupes through
    error 228, whose MARK recovery ``submit_document`` already attempted),
    so repeats are safe; out of retries the status stays SUBMITTED for
    staff to resubmit. Terminal refusals are recorded on the document and
    as a staff note. Nothing here ever reaches the customer: a document
    AADE has not registered is not issued.
    """

    number = document.document_number
    refused_before = document.mydata_error_code
    message_before = document.mydata_error_message
    try:
        return submit_document(document)
    except MyDataSendInFlight as exc:
        # Another send of it may still be running: retries would all end
        # before its deadline, so none is spent; the sweep takes it up once
        # the deadline passed with no answer.
        logger.info(
            "myDATA submission for order #%s (%s) left to the sweep: %s",
            order.id,
            number,
            exc,
        )
        return None
    except MyDataReceiptCanceling as exc:
        # The end of that cancel takes it up (``credit_receipts.go_on_with``).
        logger.info(
            "myDATA submission for order #%s (%s) waits: %s",
            order.id,
            number,
            exc,
        )
        return None
    except MyDataTransportError as exc:
        logger.warning(
            "myDATA submission transport failure for order #%s (%s): %s",
            order.id,
            number,
            exc,
        )
        if task.request.retries < task.max_retries:
            raise task.retry(exc=exc) from exc
        return None
    except MyDataDuplicateError as exc:
        logger.error(
            "myDATA submission duplicate uid for order #%s (%s, uid=%s); "
            "MARK recovery via RequestTransmittedDocs failed. Manual "
            "reconciliation required: %s",
            order.id,
            number,
            document.mydata_uid,
            exc,
        )
        with translation.override(store_language()):
            note = open_cancel.held_without_a_mark(document, exc.message)
        OrderHistory.log_note(order=order, note=note)
        return None
    except (MyDataValidationError, MyDataAuthError) as exc:
        logger.error(
            "myDATA submission terminal failure for order #%s (%s, "
            "code=%s): %s",
            order.id,
            number,
            exc.code,
            exc.message,
        )
        noted_before = (
            exc.code == refused_before and exc.code in _SENT_AGAIN_BY_THE_SWEEP
        ) or (
            isinstance(exc, MyDataAuthError) and exc.message == message_before
        )
        if not noted_before:
            # A pickup point still unknown, a date AADE still refuses, or
            # credentials still refused, is noted once, not at every sweep
            # that tries it again.
            OrderHistory.log_note(
                order=order,
                note=f"myDATA rejected {number}: {exc.code} {exc.message}",
            )
        return None
    except MyDataError as exc:
        # Catch-all for future subclasses we haven't branched on yet.
        logger.error(
            "myDATA submission unexpected error for order #%s (%s): %s",
            order.id,
            number,
            exc,
        )
        return None


@celery_app.task(
    name="order.tasks.send_invoice_to_mydata",
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    default_retry_delay=120,
)
def send_invoice_to_mydata(self, order_id: int) -> bool:
    """Submit the order's retail receipt to AADE myDATA.

    Chained from :func:`generate_order_invoice` once the PDF is rendered,
    and run by staff to resubmit a receipt that was refused or never
    answered. On success: persists MARK + ``qr_url`` on the receipt,
    regenerates the PDF (so the customer's copy carries the MARK + AADE's
    QR code), emails it, and releases the credit documents that were
    waiting for this MARK (:func:`issue_pending_credits`).
    """

    try:
        order = Order.objects.select_related(
            "user", "country", "region", "pay_way"
        ).get(id=order_id)
    except Order.DoesNotExist:
        logger.error(
            "Could not submit receipt to myDATA - Order #%s not found",
            order_id,
        )
        return False

    invoice = order.invoice
    if invoice is not None and invoice.mydata_status == MyDataStatus.CANCELED:
        # Canceled since this was queued: it has its MARK, and is not
        # registered anew.
        logger.info("Receipt %s is canceled in myDATA", invoice.invoice_number)
        return False
    if invoice is not None and not invoice.has_document():
        # Its render never finished (a worker stopped after the row was
        # committed): rendered now, number and figures as issued, since
        # whatever asks for the send (the sweep, staff) may be the only
        # thing left that will.
        try:
            invoice = generate_invoice(order, force=True)
        except Exception:
            logger.exception(
                "Failed to render receipt PDF for order #%s", order_id
            )
    if invoice is None or not invoice.has_document():
        logger.warning(
            "myDATA submission skipped for order #%s — receipt PDF not ready",
            order_id,
        )
        return False

    response = submit_document_to_mydata(self, order, invoice)
    if response is None:
        return False

    # Success: MARK + qr_url persisted. Re-render the PDF so the
    # version the customer downloads carries the authoritative AADE
    # QR (served from AADE's verification portal). ``force=True``
    # preserves ``invoice_number`` + ``issue_date`` (no counter gap).
    try:
        generate_invoice(order, force=True)
    except Exception:
        logger.exception(
            "Failed to re-render PDF with MARK for order #%s", order_id
        )

    OrderHistory.log_note(
        order=order,
        note=f"Receipt {invoice.invoice_number} registered with myDATA "
        f"(MARK={response.invoice_mark})",
    )
    # Read after the MARK is stored, never from the order loaded when this
    # task started: SHIPPED may have landed meanwhile, and its handler
    # (``handle_order_shipped``) found no MARK yet. Whichever of the two
    # comes second sends the email.
    registered = Invoice.objects.select_related("order").get(pk=invoice.pk)
    if not registered.awaits_the_parcel():
        # A receipt with movement reaches the customer when its parcel
        # leaves, so that an order canceled before then can have it
        # canceled in myDATA.
        tenant_celery.dispatch_on_commit(
            receipt_tasks.send_invoice_email, [order_id]
        )
    if registered.cancel_requested_at is not None:
        # Set aside for a cancel while it waited for its MARK (sent during
        # an outage, or corrected by staff after a refusal): it can be
        # canceled now.
        tenant_celery.dispatch_on_commit(
            credit_tasks.settle_canceled_receipt, [order_id]
        )
    tenant_celery.dispatch_on_commit(
        credit_tasks.issue_pending_credits, [order_id]
    )
    # Its parcel may be back already: the return waited for this MARK.
    return_documents.request_return_receipt(order_id)
    return True


@celery_app.task(
    name="order.tasks.retry_receipts_with_mydata", base=MonitoredTask
)
def retry_receipts_with_mydata() -> int:
    """Take up every receipt whose business with myDATA is unfinished: shipping
    never waits for it, so this sweep is how it gets done.

    - A receipt AADE may hold without having answered
      (``movement.sends_without_an_answer``: a send it did not answer and
      nothing decided since, or whose sender stopped mid-request), plain
      or with movement, held for a cancel or not, is sent again
      (``send_invoice_to_mydata``, its MARK looked up first), whose own
      retries an outage outlasts. One with movement goes plainly while its
      parcel is with the store, with ``transmissionFailure`` 3 once it left
      (``Invoice.transmission_failed_at``, «Απώλεια διασύνδεσης»). So is
      one set aside for a cancel that was never sent: the cancel needs its
      MARK.
    - A credit document (``RetailCredit``) AADE may hold without having
      answered, by the same rule, is sent again
      (``send_credit_to_mydata``), and so is one never sent.
    - A receipt set aside because its order was canceled before the parcel
      left (``Invoice.cancel_requested_at``) is settled
      (``settle_canceled_receipt``): its courier may have answered since, or
      myDATA may answer again.
    - A document whose cancel AADE did not answer
      (``mydata_cancel_unanswered_at``) is asked about
      (``decide_unanswered_cancel``).
    - The return receipt of a parcel that came back (``ReturnReceipt``) is
      sent again by the same rule, and its movement, still open in myDATA,
      is asked about again (``returns.queue_unfinished_returns``).

    The state is the guarantee: rows are found by it once
    ``MYDATA_RETRY_AFTER_MINUTES`` passed since they were last touched. A
    send may still overlap a late retry of the task's own: both send the
    same uid, AADE registers one and answers the other with error 228, and
    ``service.submit_document`` never lets that answer, or anything after a
    MARK, demote the registered row. Two settles of one receipt never
    overlap (``settle_canceled_receipt`` holds a claim across its AADE
    call).
    """

    if not mydata_config.load_config().is_ready():
        return 0
    cutoff = timezone.now() - timedelta(
        minutes=settings.MYDATA_RETRY_AFTER_MINUTES
    )
    batch = settings.MYDATA_RETRY_SWEEP_BATCH
    untouched = Invoice.objects.filter(updated_at__lte=cutoff)
    to_send = list(
        (
            sends_without_an_answer(untouched)
            # Set aside for a cancel before it was ever sent (its worker
            # stopped before the send): its registration is what lets the
            # cancel go through.
            | untouched.filter(
                cancel_requested_at__isnull=False,
                mydata_status=MyDataStatus.NOT_SENT,
            )
            # Refused before sending for a pickup point whose address the
            # carrier's catalogue lacked: its sync may have added it.
            | untouched.filter(
                mydata_status=MyDataStatus.REJECTED,
                mydata_error_code=ERROR_PICKUP_POINT_UNKNOWN,
            )
        )
        # Least recently touched first, so no batch of receipts that keep
        # failing keeps an older one out.
        .order_by("updated_at", "id")
        .values_list("order_id", flat=True)[:batch]
    )
    to_cancel = list(
        untouched.filter(cancel_requested_at__isnull=False)
        # A refused one waits for staff to correct it; its registration
        # queues the settle (``send_invoice_to_mydata``).
        .exclude(
            mydata_status__in=[MyDataStatus.REJECTED, MyDataStatus.CANCELED]
        )
        # One left to staff waits for them (``open_cancel.hold_for_staff``).
        .filter(cancel_held_for_staff_at__isnull=True)
        .exclude(order_id__in=to_send)
        .order_by("updated_at", "id")
        .values_list("order_id", flat=True)[:batch]
    )
    # One whose parcel left meanwhile goes with the loss-of-connection
    # indication: the claim of its send stamps it, under the row's lock
    # (``movement.stamp_if_left_unregistered``), before it is sent.
    # A broker that is down keeps each one as a DeferredDispatch, and the
    # sweep goes on to the next (``dispatch_on_commit``).
    for order_id in to_send:
        tenant_celery.dispatch_on_commit(send_invoice_to_mydata, [order_id])
    # Touched, so a receipt still waiting (for the courier, for its MARK)
    # goes to the back and no batch of them keeps newer ones out.
    Invoice.objects.filter(order_id__in=to_cancel).update(
        updated_at=timezone.now()
    )
    for order_id in to_cancel:
        tenant_celery.dispatch_on_commit(
            credit_tasks.settle_canceled_receipt, [order_id]
        )
    # Credit documents go through the same send and the same rule: one AADE
    # may hold without having answered is sent again, its MARK looked up
    # first (``send_credit_to_mydata``). So is one created and never sent (its
    # worker stopped, or its receipt had an open cancel, which has ended).
    sendable = RetailCredit.objects.filter(
        updated_at__lte=cutoff,
        invoice__mydata_cancel_unanswered_at__isnull=True,
    )
    credits_to_send = list(
        (
            sends_without_an_answer(sendable)
            | sendable.filter(mydata_status=MyDataStatus.NOT_SENT)
        )
        .order_by("updated_at", "id")
        .values_list("pk", flat=True)[:batch]
    )
    for credit_id in credits_to_send:
        tenant_celery.dispatch_on_commit(send_credit_to_mydata, [credit_id])
    undecided = _queue_undecided_cancels(untouched_since=cutoff, batch=batch)
    returns = return_tasks.queue_unfinished_returns(
        untouched_since=cutoff, batch=batch
    )
    if to_send or to_cancel or credits_to_send or undecided or returns:
        logger.warning(
            "Queued %s receipt(s) and %s credit document(s) myDATA did not "
            "answer for, %s receipt(s) of canceled orders, %s cancel(s) "
            "without an answer and %s unfinished return(s)",
            len(to_send),
            len(credits_to_send),
            len(to_cancel),
            undecided,
            returns,
        )
    return (
        len(to_send)
        + len(to_cancel)
        + len(credits_to_send)
        + undecided
        + returns
    )


#: The documents a cancel can be sent for, by the name a task carries.
_CANCELABLE: dict[str, type[Any]] = {
    document._meta.label_lower: document
    for document in (Invoice, RetailCredit, ReturnReceipt)
}


def _queue_undecided_cancels(*, untouched_since: datetime, batch: int) -> int:
    """Queue the documents whose cancel AADE has not answered, for the sweep;
    how many were queued. A receipt set aside because its order was canceled
    is settled instead, which asks as well."""
    queued = 0
    for kind, document in _CANCELABLE.items():
        waiting = document.objects.filter(
            mydata_cancel_unanswered_at__isnull=False,
            cancel_held_for_staff_at__isnull=True,
            updated_at__lte=untouched_since,
        )
        if document is Invoice:
            waiting = waiting.filter(cancel_requested_at__isnull=True)
        for document_id in waiting.order_by("updated_at", "id").values_list(
            "pk", flat=True
        )[:batch]:
            tenant_celery.dispatch_on_commit(
                decide_unanswered_cancel, [kind, document_id]
            )
            queued += 1
    return queued


@celery_app.task(
    name="order.tasks.decide_unanswered_cancel",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def decide_unanswered_cancel(kind: str, document_id: int) -> str:
    """Ask AADE whether it canceled a document whose cancel it did not answer
    (``mydata.decide_cancel``), and tell staff in the order's history. It only
    asks: nothing is canceled here. What waited for the answer goes on
    (``credit_receipts.go_on_with``). Returns what became of it."""
    model = _CANCELABLE[kind]
    document = model.objects.select_related("order").get(pk=document_id)
    claim = cancel_claim.document_claim(document)
    if not cancel_claim.take(claim, document.order_id):
        return "busy"
    try:
        document.refresh_from_db()
        if document.mydata_cancel_unanswered_at is None:
            return "decided_already"
        if document.cancel_held_for_staff_at is not None:
            return "held_for_staff"
        try:
            verdict = mydata.decide_cancel(document)
        except MyDataNotListedError:
            return open_cancel.ask_later_or_hold(
                document, open_cancel.NOT_LISTED
            )
        except MyDataAuthError:
            return open_cancel.ask_later_or_hold(
                document, open_cancel.CREDENTIALS_REFUSED
            )
        match verdict:
            case CancelNotKnown():
                # To the back of the sweep.
                document.save(update_fields=["updated_at"])
                return "not_known"
            case Canceled():
                note = (
                    f"{document.document_number} cancelled in myDATA "
                    f"({verdict.proof})."
                )
                outcome = "canceled"
            case NotCanceled():
                note = (
                    f"myDATA did not cancel {document.document_number}: the "
                    "cancellation that got no answer was never made, and the "
                    "document stands, so what waited for it goes on. If it was "
                    "issued in error, cancel it again."
                )
                outcome = "stands"
            case _:
                assert_never(verdict)
        OrderHistory.log_note(order=document.order, note=note)
        if outcome == "canceled":
            _note_what_is_left(document)
        return outcome
    finally:
        cancel_claim.give_up(claim)
        credit_tasks.go_on_with(document)


@celery_app.task(
    name="order.tasks.send_credit_to_mydata",
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    default_retry_delay=120,
)
def send_credit_to_mydata(self, credit_id: int) -> bool:
    """Submit one retail credit document (11.4) to AADE myDATA.

    Linked to the MARK of the receipt it credits. On success the PDF is
    rendered and emailed. Staff resubmit a refused one with this task.

    The credit's claim is held from the read of the row across the send, so a
    sale put back meanwhile (``order.lifecycle.kept_goods``) either sees the
    send or has withdrawn the credit. While another act holds it this is
    retried, then left to the sweep.
    """

    credit = (
        RetailCredit.objects.select_related(
            "order", "order__user", "order__country", "invoice"
        )
        .filter(pk=credit_id)
        .first()
    )
    if credit is None:
        logger.error(
            "Could not submit credit to myDATA - credit #%s not found",
            credit_id,
        )
        return False
    claim = cancel_claim.document_claim(credit)
    if not cancel_claim.take(claim, credit.order_id):
        if self.request.retries < self.max_retries:
            raise self.retry()
        return False
    try:
        # As the holder before us left it.
        credit.refresh_from_db()
        return _send_credit(self, credit)
    finally:
        cancel_claim.give_up(claim)


def _send_credit(task: Any, credit: RetailCredit) -> bool:
    if credit.mydata_status == MyDataStatus.CANCELED:
        # Withdrawn since this was queued, or canceled.
        return False
    if credit.mydata_mark:
        return True
    if open_cancel.why_wait(credit.invoice) is not None:
        logger.info(
            "Credit #%s waits: a cancel of its receipt is open", credit.pk
        )
        return False
    if credit.invoice.mydata_status == MyDataStatus.CANCELED:
        withdraw_of_a_canceled_receipt(credit)
        return False
    if not credit.invoice.mydata_mark:
        logger.warning(
            "Credit #%s waits for the MARK of receipt %s",
            credit.pk,
            credit.invoice.invoice_number,
        )
        return False

    order = credit.order
    response = submit_document_to_mydata(task, order, credit)
    if response is None:
        return False

    OrderHistory.log_note(
        order=order,
        note=f"Credit receipt {credit.credit_number} registered with "
        f"myDATA (MARK={response.invoice_mark}, credits receipt "
        f"{credit.invoice.invoice_number})",
    )
    tenant_celery.dispatch_on_commit(
        credit_tasks.send_credit_email, [credit.pk]
    )
    return True


def withdraw_of_a_canceled_receipt(
    document: ReturnReceipt | RetailCredit,
) -> bool:
    """The retail receipt *document* names was canceled in myDATA before this
    one was registered: it is never sent, and is closed as canceled, its
    number used. Returns whether AADE holds it after all.

    A send of it that AADE did not answer may have registered it, so its MARK
    is looked up first. Found, it stands until staff cancel it; not decided
    yet, the sweep asks again. One AADE says it holds (228) is never withdrawn
    on a lookup that finds nothing."""
    if (
        type(document)
        ._default_manager.filter(held_by_aade_q(), pk=document.pk)
        .exists()
    ):
        asked_at = timezone.now()
        try:
            verdict = mydata_lookup.look_up_mark(document)
        except MyDataAuthError:
            verdict = MarkLookup.UNKNOWN
        if verdict is MarkLookup.FOUND:
            return True
        deadline = document.mydata_send_deadline
        if (
            verdict is MarkLookup.UNKNOWN
            or document.mydata_error_code == ERROR_DUPLICATE_UID
            or (deadline is not None and asked_at < deadline)
        ):
            # To the back of the sweep.
            document.save(update_fields=["updated_at"])
            return False
    return_documents.withdraw_unsent(
        document,
        code=ERROR_RECEIPT_CANCELED,
        because=(
            f"receipt {document.invoice.invoice_number}, which it names, was "
            "canceled there first"
        ),
    )
    return False


def cancel_registered_document(task, order: Order, document) -> bool:
    """Send ``CancelInvoice`` for a registered document issued in error.

    One cancel per document at a time: a claim
    (``cancel_claim.document_claim``) is taken before the document is read
    again and held across the AADE call, so two confirmed clicks, or a
    staff cancel racing the automatic settle of a canceled order's
    receipt, never send ``CancelInvoice`` twice. A cancel that finds the
    claim taken sends nothing and returns False (staff can confirm again
    later); one that finds the document already canceled sends nothing
    and returns True. No row lock is held across the AADE call.
    """
    claim = cancel_claim.document_claim(document)
    if not cancel_claim.take(claim, order.id):
        logger.warning(
            "myDATA cancellation of %s (order #%s) skipped - a cancel, or "
            "the send of its return receipt, is running",
            document.document_number,
            order.id,
        )
        return False
    try:
        # Not the instance the task loaded: the claim holder before us
        # may have canceled it since.
        document = type(document).objects.get(pk=document.pk)
        return _send_cancellation(task, order, document)
    finally:
        cancel_claim.give_up(claim)
        credit_tasks.go_on_with(document)


def _send_cancellation(task, order: Order, document) -> bool:

    if document.mydata_status == MyDataStatus.CANCELED:
        logger.info(
            "myDATA cancellation of %s (order #%s) skipped - already canceled",
            document.document_number,
            order.id,
        )
        return True

    if not document.mydata_mark:
        logger.warning(
            "myDATA cancellation skipped for order #%s — %s has no MARK",
            order.id,
            document.document_number,
        )
        return False

    if (replaced := cancel_claim.replaced_receipt(document)) is not None:
        logger.warning(
            "myDATA cancellation of %s (order #%s) refused - another receipt "
            "took the place of %s",
            document.document_number,
            order.id,
            replaced.invoice_number,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"{document.document_number} was not canceled in myDATA: the "
                f"sale of receipt {replaced.invoice_number} was put back with "
                "a new receipt, and the two would then be in force together."
            ),
        )
        return False

    try:
        canceled = _cancel_at_aade(document)
    except MyDataDocumentInForce as refused:
        logger.warning(
            "myDATA cancellation of %s (order #%s) refused - %s",
            document.document_number,
            order.id,
            refused,
        )
        with translation.override(store_language()):
            note = _("%(receipt)s was not canceled in myDATA. %(why)s") % {
                "receipt": document.document_number,
                "why": open_cancel.what_to_cancel_first(refused.documents),
            }
        OrderHistory.log_note(order=order, note=note)
        return False
    except MyDataTransportError as exc:
        if task.request.retries < task.max_retries:
            raise task.retry(exc=exc) from exc
        logger.error(
            "myDATA cancellation exhausted retries for order #%s: %s",
            order.id,
            exc,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"It is not known yet whether myDATA canceled "
                f"{document.document_number}. The platform asks myDATA by "
                "itself, and notes the answer here."
            ),
        )
        return False
    except MyDataError as exc:
        logger.error(
            "myDATA cancellation terminal failure for order #%s: %s",
            order.id,
            exc,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"myDATA refused to cancel {document.document_number}: "
                f"{exc.code} {exc.message}"
            ),
        )
        return False

    if canceled is None:
        # Integration disabled — treat as no-op success so the admin
        # action doesn't loop on retries.
        return True

    OrderHistory.log_note(
        order=order,
        note=f"{document.document_number} cancelled in myDATA "
        f"({canceled.proof})",
    )
    _note_what_is_left(document)
    return True


def _note_what_is_left(document: Any) -> None:
    """*document* is canceled in myDATA: if it was the order's receipt, the
    order's history says what the sale needs now
    (``receipt_rules.left_to_document``)."""
    if not isinstance(document, Invoice):
        return
    # The order as it is now, not as this task found it.
    canceled = Invoice.objects.select_related("order").get(pk=document.pk)
    with translation.override(store_language()):
        OrderHistory.log_note(
            order=canceled.order, note=left_to_document(canceled)
        )


def _cancel_at_aade(document) -> Canceled | None:
    """Cancel *document* at AADE and record it; ``None`` when myDATA is off.

    A refusal may be AADE's answer to a second cancel (error 251), the first
    one's answer having been lost: the cancellation it holds is looked up and
    recorded, or the row would stay registered for good. The refusal is raised
    only when AADE holds none. While that is not known it is no answer
    (``MyDataTransportError``)."""
    try:
        response = mydata.cancel_document(document)
    except MyDataValidationError as refusal:
        try:
            verdict = mydata.decide_cancel(document)
        except MyDataNotListedError:
            if refusal.code == ERROR_ALREADY_CANCELED:
                raise
            raise refusal from None
        match verdict:
            case Canceled():
                return verdict
            case NotCanceled():
                raise
            case CancelNotKnown():
                raise MyDataTransportError(
                    refusal.message, code=refusal.code
                ) from refusal
            case _:
                assert_never(verdict)
    return None if response is None else Canceled(response.cancellation_mark)


@celery_app.task(
    name="order.tasks.cancel_mydata_invoice",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def cancel_mydata_invoice(self, *, receipt_id: int) -> bool:
    """Send a ``CancelInvoice`` for a registered receipt issued in error (admin
    only): a sale that did not happen is undone by a credit document, never by
    canceling its receipt.

    It cancels the receipt that staff saw, and no other: by the time a retry
    runs the order may have another (``receipts.issue_receipt_for_staff``).
    Given by name, so that no other number is ever taken for it.
    """
    invoice = (
        Invoice.objects.select_related("order").filter(pk=receipt_id).first()
    )
    if invoice is None:
        return False
    return cancel_registered_document(self, invoice.order, invoice)


@celery_app.task(
    name="order.tasks.cancel_mydata_credit",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def cancel_mydata_credit(self, credit_id: int) -> bool:
    """Send a ``CancelInvoice`` for a credit document issued in error
    (admin only)."""

    credit = (
        RetailCredit.objects.select_related("order")
        .filter(pk=credit_id)
        .first()
    )
    if credit is None:
        return False
    return cancel_registered_document(self, credit.order, credit)
