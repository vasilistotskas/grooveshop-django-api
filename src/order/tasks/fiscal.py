"""Fiscal document tasks: receipts, invoices, credits, myDATA."""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from redis.exceptions import LockError

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import (
    TRANSIENT_ERRORS,
)
from emails.send import send_email, was_sent
from emails.transport import Attachment
from order.accounting import credit_documents, mydata, return_documents
from order.accounting.invoicing import generate_invoice
from order.accounting.movement import sends_without_an_answer
from order.accounting.mydata import (
    MyDataAuthError,
    MyDataDuplicateError,
    MyDataError,
    MyDataNotListedError,
    MyDataSendInFlight,
    MyDataTransportError,
    MyDataValidationError,
    submit_document,
)
from order.accounting.mydata import config as mydata_config
from order.accounting.mydata.lookup import find_cancellation_mark
from order.accounting.mydata.persistence import record_cancellation
from order.accounting.mydata.types import (
    ERROR_MARK_NOT_FOUND,
    ERROR_PICKUP_POINT_UNKNOWN,
)
from order.accounting.receipt_render import render_credit_pdf
from order.accounting.receipt_rules import (
    ReceiptDeferred,
    ReceiptNotIssuable,
)
from order.models import (
    Order,
    OrderHistory,
    RetailCredit,
)
from order.models.invoice import Invoice, MyDataStatus
from order.tasks.returns import queue_unfinished_returns
from tenant.celery import dispatch_on_commit

logger = logging.getLogger(__name__)


RECEIPT_DEFERRED_FLAG = "receipt_deferred"


def set_receipt_deferred(order_id: int, deferred: bool) -> None:
    """Record, or clear, that the order's receipt waits for a refund claim
    still PENDING (``order.accounting.invoicing.ReceiptDeferred``)."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if (
            order is None
            or bool((order.metadata or {}).get(RECEIPT_DEFERRED_FLAG))
            == deferred
        ):
            return
        metadata = dict(order.metadata or {})
        if deferred:
            metadata[RECEIPT_DEFERRED_FLAG] = True
        else:
            metadata.pop(RECEIPT_DEFERRED_FLAG)
        order.metadata = metadata
        order.save(update_fields=["metadata"])


@celery_app.task(
    name="order.tasks.generate_order_invoice",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def generate_order_invoice(self, order_id: int) -> bool:
    """Issue the order's retail receipt (myDATA 11.1): the row and its PDF,
    then the submission to AADE (``send_invoice_to_mydata``).

    Dispatched when a carrier's voucher or parcel is created, before the
    pickup (``issue_receipt_for_pickup``), when the order
    ships (``handle_order_shipped``, for an order no carrier takes), both
    while ``MyDataConfig.issues_automatically``, or by staff from the order.
    Exactly once per order: ``order.accounting.invoicing.generate_invoice`` returns
    the existing row, and an order whose receipt already carries a MARK
    has nothing left to issue. ``generate_invoice`` refuses an order that
    is not a shipped receipt order (an invoice order is issued by hand in
    timologio) and a store that issues outside the platform, whoever
    asked; that refusal is final, not retried. An order whose refunds are not all
    placed on the receipt yet (a claim still PENDING holds the room,
    ``ReceiptDeferred``) is flagged ``receipt_deferred``; the periodic
    ``allocate_credit_sources`` asks for the receipt again once they are.
    """

    try:
        order = Order.objects.select_related(
            "country", "region", "pay_way"
        ).get(id=order_id)
    except Order.DoesNotExist:
        logger.error(
            "Could not issue receipt - Order #%s not found",
            order_id,
            extra={"order_id": order_id},
        )
        return False

    try:
        invoice = generate_invoice(order)
    except ReceiptDeferred as waiting:
        logger.info(
            "Receipt of order #%s waits: %s",
            order_id,
            waiting,
            extra={"order_id": order_id},
        )
        set_receipt_deferred(order_id, True)
        return False
    except ReceiptNotIssuable as refusal:
        logger.info(
            "No receipt issued for order #%s: %s",
            order_id,
            refusal,
            extra={"order_id": order_id},
        )
        # Not waiting for a refund any more: it is final (fully refunded,
        # myDATA off, not a receipt order), so nothing asks again.
        set_receipt_deferred(order_id, False)
        return False
    except Exception as e:
        logger.exception(
            "Error generating receipt for order #%s",
            order_id,
            extra={"order_id": order_id, "error": str(e)},
        )
        if self.request.retries < self.max_retries:
            raise self.retry(exc=e) from e
        return False

    set_receipt_deferred(order_id, False)
    logger.info(
        "Receipt %s ready for order #%s", invoice.invoice_number, order_id
    )
    if not invoice.has_document():
        # A row without a file is resumed by the next retry or an admin
        # regeneration; there is nothing to register yet.
        return True
    if invoice.mydata_mark:
        return True

    dispatch_on_commit(send_invoice_to_mydata, [order_id])
    return True


INVOICE_EMAIL_SENT_FLAG = "invoice_email_sent"


def _credit_email_flag(credit_id: int) -> str:
    return f"credit_email_sent_{credit_id}"


def _reserve_document_email(order_id: int, flag: str) -> bool:
    """Reserve-before-send for a retail document's email.

    Returns ``True`` when this caller won the race. The flag lives
    under ``Order.metadata`` so it survives task retries and
    concurrent webhook bursts.
    """
    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order_id)
        if order.metadata and order.metadata.get(flag):
            return False
        if not order.metadata:
            order.metadata = {}
        order.metadata[flag] = True
        order.save(update_fields=["metadata"])
    return True


def _release_document_email(order_id: int, flag: str) -> None:
    """Clear a document email's reservation on permanent failure."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if order is None or not order.metadata:
            return
        if order.metadata.pop(flag, None) is not None:
            order.save(update_fields=["metadata"])


def _send_document_email(document, *, is_credit: bool) -> bool:
    """Email the document's PDF to the buyer; whether it went out."""
    # ``storage.open`` works for both S3 and FileSystem — streams
    # from S3 in prod, opens the file in dev. ``.read()`` is fine
    # at these sizes (≤ ~50kB typical).
    with document.document_file.open("rb") as fh:
        pdf_bytes = fh.read()
    deliveries = send_email(
        "order.credit_issued" if is_credit else "order.receipt_issued",
        document,
        attachments=[
            Attachment(
                filename=f"{document.document_number}.pdf",
                content=pdf_bytes,
                mimetype="application/pdf",
            )
        ],
    )
    return was_sent(deliveries)


@celery_app.task(
    name="order.tasks.send_invoice_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_invoice_email(self, order_id: int) -> bool:
    """Email the registered retail receipt's PDF to the buyer.

    Chained from ``send_invoice_to_mydata`` once the MARK is persisted and
    the PDF carries it. Idempotent via ``INVOICE_EMAIL_SENT_FLAG`` in
    ``Order.metadata`` so a retry doesn't re-send. Released on permanent
    failure so an admin can resend manually.
    """
    email_sent = False
    try:
        if (self.request.retries == 0) and (
            not _reserve_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
        ):
            logger.info(
                "Receipt email already sent for order #%s, skipping",
                order_id,
            )
            return True

        order = Order.objects.select_related(
            "user", "country", "region", "pay_way"
        ).get(id=order_id)
        invoice = getattr(order, "invoice", None)
        if invoice is None or not invoice.has_document():
            # A row with no PDF is recoverable, so retry rather than give
            # up on the first look: the registration clears the PDF
            # rendered before it (it prints no MARK) until its re-render
            # stores the registered one.
            if invoice is not None and self.request.retries < self.max_retries:
                logger.warning(
                    "Receipt PDF for order #%s is not ready — retrying",
                    order_id,
                )
                raise self.retry(countdown=self.default_retry_delay)

            _release_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
            logger.error(
                "Receipt email abandoned for order #%s — no PDF after %s "
                "attempt(s); the receipt needs regenerating by hand",
                order_id,
                self.request.retries + 1,
            )
            return False

        if not invoice.is_deliverable():
            # Read now, not when the email was queued: the receipt may wait
            # for its parcel (a canceled order's set aside under the
            # cancel's lock, a movement receipt before the pickup) or have
            # been canceled in myDATA since. Whoever makes it deliverable
            # queues the email again, so the reservation goes back.
            _release_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
            logger.info(
                "Receipt email for order #%s not sent: the receipt is not "
                "for the customer now",
                order_id,
            )
            return False

        if not _send_document_email(invoice, is_credit=False):
            logger.info(
                "Receipt email for order #%s not sent: turned off", order_id
            )
            return True
        email_sent = True

        logger.info(
            "Receipt email sent for order #%s (%s)",
            order.id,
            invoice.invoice_number,
        )
        OrderHistory.log_note(
            order=order,
            note=f"Receipt {invoice.invoice_number} emailed to {order.email}",
        )
        return True

    except Order.DoesNotExist:
        logger.error(
            "Could not send receipt email - Order #%s not found", order_id
        )
        return False

    except Exception as e:
        logger.exception(
            "Error sending receipt email for order #%s",
            order_id,
            extra={"order_id": order_id, "error": str(e)},
        )
        if email_sent:
            # The message is already with the relay. Whatever failed
            # after it (the history note, the logging call) must not put
            # the customer through a second email — the reservation is
            # only consulted on the first attempt, so a retry here would
            # send again, up to max_retries times.
            logger.error(
                "receipt email for order #%s was sent but the bookkeeping "
                "after it failed: %s",
                order_id,
                e,
                extra={"order_id": order_id, "error": str(e)},
            )
            return True

        if self.request.retries < self.max_retries:
            raise self.retry(exc=e) from e
        # Unconditionally, NOT "if this attempt reserved": the slot is
        # claimed on attempt 0, which always retries while attempts
        # remain, so a per-attempt flag is always False by now.
        _release_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
        return False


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
        OrderHistory.log_note(
            order=order,
            note=(
                f"myDATA duplicate uid for {number}; automatic MARK "
                "recovery failed — manual reconciliation required "
                f"(uid={document.mydata_uid})"
            ),
        )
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
            exc.code == refused_before == ERROR_PICKUP_POINT_UNKNOWN
        ) or (
            isinstance(exc, MyDataAuthError) and exc.message == message_before
        )
        if not noted_before:
            # A pickup point still unknown, or credentials still refused,
            # is noted once, not at every sweep that tries it again.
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

    invoice = getattr(order, "invoice", None)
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
        dispatch_on_commit(send_invoice_email, [order_id])
    if registered.cancel_requested_at is not None:
        # Set aside for a cancel while it waited for its MARK (sent during
        # an outage, or corrected by staff after a refusal): it can be
        # canceled now.
        dispatch_on_commit(settle_canceled_receipt, [order_id])
    dispatch_on_commit(issue_pending_credits, [order_id])
    # Its parcel may be back already: the return waited for this MARK.
    return_documents.request_return_receipt(order_id)
    return True


def issue_receipt_for_pickup(order_id: int) -> None:
    """A carrier's voucher or parcel was recorded for the order: issue its
    receipt now, before the pickup, with movement indication
    (``order.accounting.movement``). Called on the order's first tracking
    number, the one place every carrier path records a live shipment
    (``issue_receipt_when_the_shipment_is_live``).

    Only where the platform issues the store's receipts by itself
    (``MyDataConfig.issues_automatically``); a store that issues by hand
    does it from the order, and a store that issues outside the platform
    sees nothing change. Shipping never waits for it: a myDATA that does
    not answer leaves the receipt issued under AADE's loss-of-connection
    procedure (``Invoice.transmission_failed_at``), transmitted again by
    ``retry_receipts_with_mydata``.
    """

    if mydata_config.load_config().issues_automatically():
        dispatch_on_commit(generate_order_invoice, [order_id])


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
      (``send_credit_to_mydata``).
    - A receipt set aside because its order was canceled before the parcel
      left (``Invoice.cancel_requested_at``) is settled
      (``settle_canceled_receipt``): its courier may have answered since, or
      myDATA may answer again.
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
        # One myDATA cannot see waits for staff (``_hold_for_staff``).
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
        dispatch_on_commit(send_invoice_to_mydata, [order_id])
    # Touched, so a receipt still waiting (for the courier, for its MARK)
    # goes to the back and no batch of them keeps newer ones out.
    Invoice.objects.filter(order_id__in=to_cancel).update(
        updated_at=timezone.now()
    )
    for order_id in to_cancel:
        dispatch_on_commit(settle_canceled_receipt, [order_id])
    # Credit documents go through the same send and the same rule: one AADE
    # may hold without having answered is sent again, its MARK looked up
    # first (``send_credit_to_mydata``).
    credits_to_send = list(
        sends_without_an_answer(
            RetailCredit.objects.filter(updated_at__lte=cutoff)
        )
        .order_by("updated_at", "id")
        .values_list("pk", flat=True)[:batch]
    )
    for credit_id in credits_to_send:
        dispatch_on_commit(send_credit_to_mydata, [credit_id])
    returns = queue_unfinished_returns(untouched_since=cutoff, batch=batch)
    if to_send or to_cancel or credits_to_send or returns:
        logger.warning(
            "Queued %s receipt(s) and %s credit document(s) myDATA did not "
            "answer for, %s receipt(s) of canceled orders and %s unfinished "
            "return(s)",
            len(to_send),
            len(credits_to_send),
            len(to_cancel),
            returns,
        )
    return len(to_send) + len(to_cancel) + len(credits_to_send) + returns


def receipt_claim_key(order_id: int) -> str:
    return f"mydata:settle_canceled_receipt:{order_id}"


@celery_app.task(
    name="order.tasks.settle_canceled_receipt",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=5,
    retry_backoff=True,
    retry_jitter=True,
)
def settle_canceled_receipt(order_id: int) -> str:
    """Settle the receipt of an order canceled before its parcel left
    (``invoicing.hold_receipt_for_cancel``), once the courier answered the
    cancel (``metadata['cancellation']['shipment_cancel']``, the answer the
    cancel paths record):

    - the courier stopped the parcel, or there was none to stop: the sale
      and the movement never happened and the receipt was never handed to
      the customer, so it is canceled in myDATA (``CancelInvoice``) and no
      credit document follows;
    - the courier refused, or never answered: the parcel may be on its way,
      so the receipt stands, reaches the customer and goes the credit path
      (``issue_pending_credits``), as for any refund after a receipt.

    Only AADE refusing the cancel (``MyDataValidationError``) sends the
    receipt the credit path as well, with the reason in an order note;
    unless the refusal is a 301 and AADE does not list the receipt either:
    the store's credentials do not reach it, and it is held for staff
    (``_hold_for_staff``), with one note, out of the sweep.
    Credentials AADE refuses keep it set aside, with a note for staff; no
    answer from AADE (``MyDataTransportError``, a ``ConnectionError``) is
    retried here, then by ``retry_receipts_with_mydata``. Before any
    receipt goes the credit path AADE is asked whether it already holds a
    cancellation (a cancel whose answer was lost), so a receipt is never
    both canceled and credited. A receipt not registered yet waits for its
    MARK, whose arrival queues this again (``send_invoice_to_mydata``); one
    AADE refused waits for staff to correct and send it, and they are told.

    One settle per receipt at a time: the cancel's receiver, the courier's
    answer and the sweep may each queue it, and a claim
    (``cache.lock``, ``MYDATA_SETTLE_CLAIM_SECONDS``) is held from the read
    of the state, under the order's and the receipt's row locks, across
    the AADE calls, so a second run returns at once instead of sending
    ``CancelInvoice`` again and leaving AADE's "already canceled" error
    on the receipt. A claim that outlives a dead worker expires, and the
    run after it finds the cancellation AADE recorded
    (``find_cancellation_mark``). Shipping never waits on any of it.
    Returns what became of the receipt.
    """
    claim = cache.lock(
        receipt_claim_key(order_id),
        timeout=settings.MYDATA_SETTLE_CLAIM_SECONDS,
    )
    if not claim.acquire():
        return "settling_elsewhere"
    try:
        return _settle_canceled_receipt(order_id)
    finally:
        try:
            claim.release()
        except LockError:
            # The lease ran out and is another run's now; leaving it alone
            # is the point of the token.
            logger.warning(
                "Settling the receipt of order #%s outlasted its claim",
                order_id,
            )


def _settle_canceled_receipt(order_id: int) -> str:

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        invoice = (
            Invoice.objects.select_for_update()
            .filter(order_id=order_id, cancel_requested_at__isnull=False)
            .exclude(mydata_status=MyDataStatus.CANCELED)
            .first()
        )
        if order is None or invoice is None:
            return "nothing_to_settle"
        if invoice.cancel_held_for_staff_at is not None:
            # Its order's note told staff; they settle it (``_hold_for_staff``).
            return "held_for_staff"
        answer = ((order.metadata or {}).get("cancellation") or {}).get(
            "shipment_cancel"
        )
        if answer is None:
            # A staff or system cancel asks the courier after its commit;
            # recording the answer queues this again
            # (``order_shipment_cancel_answered``).
            return "courier_not_answered"
        courier_stopped = "error" not in answer
        if courier_stopped and not invoice.mydata_mark:
            if invoice.mydata_status == MyDataStatus.REJECTED:
                OrderHistory.log_note(
                    order=order,
                    note=(
                        f"Receipt {invoice.invoice_number} of the canceled "
                        "order was refused by myDATA "
                        f"({invoice.mydata_error_code} "
                        f"{invoice.mydata_error_message}). Correct it and "
                        'press "Send receipt to myDATA": once it is '
                        "registered it is canceled in myDATA."
                    ),
                )
                return "awaiting_correction"
            # Still to be registered (its sends went unanswered): it is
            # canceled once it has its MARK.
            return "awaiting_mark"

    try:
        if not courier_stopped:
            return _credit_receipt_instead(
                order,
                invoice,
                f"the courier did not stop the parcel ({answer['error']})",
            )
        try:
            response = mydata.cancel_document(invoice)
        except MyDataValidationError as exc:
            logger.error(
                "myDATA refused to cancel receipt %s of canceled order #%s: %s",
                invoice.invoice_number,
                order_id,
                exc,
            )
            try:
                return _credit_receipt_instead(
                    order,
                    invoice,
                    f"myDATA refused to cancel it: {exc.code} {exc.message}",
                )
            except MyDataNotListedError:
                if exc.code != ERROR_MARK_NOT_FOUND:
                    raise
                return _hold_for_staff(order, invoice)
    except MyDataAuthError as exc:
        logger.error(
            "myDATA refused the store's credentials while settling receipt "
            "%s of canceled order #%s: %s",
            invoice.invoice_number,
            order_id,
            exc,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"myDATA refused the store's credentials ({exc.message}): "
                f"receipt {invoice.invoice_number} of the canceled order "
                "stays set aside and is settled once they work."
            ),
        )
        return "credentials_refused"
    if response is None:
        return "myDATA_not_ready"
    OrderHistory.log_note(
        order=order,
        note=(
            f"Receipt {invoice.invoice_number} canceled in myDATA: the order "
            "was canceled before its parcel left (cancellation MARK="
            f"{response.cancellation_mark})"
        ),
    )
    return "canceled"


def _credit_receipt_instead(order: Order, invoice, reason: str) -> str:
    """The receipt of a canceled order stands after all: unless AADE holds
    a cancellation of it already (a cancel whose answer was lost), it is
    released to the credit path, handed to the customer, and staff are
    told why. Raises ``MyDataTransportError`` when AADE cannot be asked,
    so the receipt stays set aside for a retry."""

    if invoice.mydata_mark:
        cancellation_mark = find_cancellation_mark(invoice)
        if cancellation_mark is not None:
            record_cancellation(invoice, cancellation_mark=cancellation_mark)
            OrderHistory.log_note(
                order=order,
                note=(
                    f"Receipt {invoice.invoice_number} was already canceled "
                    "in myDATA (cancellation MARK="
                    f"{cancellation_mark}); no credit document is issued."
                ),
            )
            return "canceled"
    return _release_to_credit(order, invoice, reason)


def _release_to_credit(order: Order, invoice, reason: str) -> str:
    """Release the receipt of a canceled order from its hold: it stands,
    goes the credit path, reaches the customer, and an order note says
    why (*reason*)."""

    with transaction.atomic():
        # The MARK as it is now, under the row lock: a registration that
        # lands while this settles saw the hold and left the email to
        # whoever releases it; one that lands after this commits sees the
        # hold gone and sends the email itself.
        current = (
            Invoice.objects.select_for_update()
            .filter(pk=invoice.pk, cancel_requested_at__isnull=False)
            .exclude(mydata_status=MyDataStatus.CANCELED)
            .first()
        )
        if current is None:
            return "nothing_to_settle"
        current.cancel_requested_at = None
        current.save(update_fields=["cancel_requested_at", "updated_at"])
        OrderHistory.log_note(
            order=order,
            note=(
                f"Receipt {invoice.invoice_number} of the canceled order is "
                f"not canceled in myDATA: {reason}. A credit document is "
                "issued instead."
            ),
        )
        dispatch_on_commit(issue_pending_credits, [order.id])
        # The parcel the courier did not stop may be back already.
        return_documents.request_return_receipt(order.id)
        if current.mydata_mark:
            # It stands, so it reaches the customer (``awaits_the_parcel``).
            dispatch_on_commit(send_invoice_email, [order.id])
        elif (
            current.mydata_status == MyDataStatus.NOT_SENT
            or sends_without_an_answer(
                Invoice.objects.filter(pk=current.pk)
            ).exists()
        ):
            # Never sent (its worker stopped before the send), or AADE may
            # hold it without having answered: sent now, its MARK looked
            # up first, so its credits and email do not wait for the
            # sweep, which takes up one whose send is still in flight once
            # it is not. Its registration releases the credits and the
            # email.
            dispatch_on_commit(send_invoice_to_mydata, [order.id])
    return "credited"


def _hold_for_staff(order: Order, invoice) -> str:
    """Stop settling a receipt myDATA cannot see: it answered its cancel
    with 301 past ``MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES`` of the
    registration, and does not list it either (``find_cancellation_mark``),
    so the store's current credentials do not reach it. It may be
    registered, or already canceled, under others: a credit could count a
    tax document twice, and asking again changes nothing. It stays set
    aside (counted on the dashboard), out of the sweep, and one order note
    tells staff, who cancel it in myDATA or issue its credit documents
    (:func:`credit_receipt_held_for_staff`)."""

    now = timezone.now()
    with transaction.atomic():
        held = Invoice.objects.filter(
            pk=invoice.pk,
            cancel_requested_at__isnull=False,
            cancel_held_for_staff_at__isnull=True,
        ).update(cancel_held_for_staff_at=now, updated_at=now)
        if held:
            OrderHistory.log_note(
                order=order,
                note=(
                    f"myDATA cannot see receipt {invoice.invoice_number} "
                    "with the store's current myDATA credentials: it "
                    "answers its cancel with 301 (not found) and does not "
                    "list it. Check with your accountant whether it was "
                    "registered or canceled under other credentials, then "
                    'press "Cancel receipt in myDATA (issued in error)" or '
                    '"Issue credit documents (myDATA)". It is not settled '
                    "automatically."
                ),
            )
    return "held_for_staff"


def credit_receipt_held_for_staff(order: Order) -> bool:
    """Staff's way to credit a receipt held for them
    (:func:`_hold_for_staff`): it stands, and goes the credit path like
    any other canceled order's receipt that was not canceled in myDATA.
    Returns ``False`` when the order has no receipt held for staff."""

    invoice = (
        Invoice.objects.filter(
            order=order,
            cancel_requested_at__isnull=False,
            cancel_held_for_staff_at__isnull=False,
        )
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .first()
    )
    if invoice is None:
        return False
    return (
        _release_to_credit(
            order,
            invoice,
            "myDATA could not see it with the store's credentials, and "
            "staff issued its credit documents",
        )
        == "credited"
    )


@celery_app.task(
    name="order.tasks.issue_pending_credits",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def issue_pending_credits(self, order_id: int) -> list[int]:
    """Issue every retail credit document the order owes.

    Creates the missing ones (``order.accounting.credit_documents``: one per ledger
    refund, one settlement for an order closed without a sale) and submits
    each credit that is not yet registered (one a run died before
    submitting, or AADE refused, is simply sent again). Dispatched by every
    trigger (a refund, an order closing, the receipt being registered,
    staff) and idempotent: with nothing owed and everything registered it
    does nothing.
    """

    credit_documents.create_pending_credits(order_id)
    pending = list(
        RetailCredit.objects.filter(order_id=order_id, mydata_mark__isnull=True)
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .order_by("id")
        .values_list("pk", flat=True)
    )
    for credit_id in pending:
        dispatch_on_commit(send_credit_to_mydata, [credit_id])
    return pending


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
    if credit.mydata_mark:
        return True
    if not credit.invoice.mydata_mark:
        logger.warning(
            "Credit #%s waits for the MARK of receipt %s",
            credit.pk,
            credit.invoice.invoice_number,
        )
        return False

    order = credit.order
    response = submit_document_to_mydata(self, order, credit)
    if response is None:
        return False

    OrderHistory.log_note(
        order=order,
        note=f"Credit receipt {credit.credit_number} registered with "
        f"myDATA (MARK={response.invoice_mark}, credits receipt "
        f"{credit.invoice.invoice_number})",
    )
    dispatch_on_commit(send_credit_email, [credit_id])
    return True


@celery_app.task(
    name="order.tasks.send_credit_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_credit_email(self, credit_id: int) -> bool:
    """Render a registered credit document's PDF and email it to the buyer.

    Idempotent per credit through a flag in ``Order.metadata``, released on
    permanent failure so staff can resend.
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
            "Could not send credit email - credit #%s not found", credit_id
        )
        return False
    order = credit.order
    flag = _credit_email_flag(credit_id)
    email_sent = False
    try:
        if (self.request.retries == 0) and (
            not _reserve_document_email(order.id, flag)
        ):
            return True
        # Rendered here, after the MARK landed, so the PDF carries it and
        # AADE's QR; a retry re-renders from the same frozen figures.
        render_credit_pdf(credit)
        if not _send_document_email(credit, is_credit=True):
            logger.info(
                "Credit email for credit #%s not sent: turned off", credit_id
            )
            return True
        email_sent = True
        OrderHistory.log_note(
            order=order,
            note=f"Credit receipt {credit.credit_number} emailed to "
            f"{order.email}",
        )
        return True
    except Exception as e:
        logger.exception(
            "Error sending credit email for credit #%s",
            credit_id,
            extra={"credit_id": credit_id, "error": str(e)},
        )
        if email_sent:
            return True
        if self.request.retries < self.max_retries:
            raise self.retry(exc=e) from e
        _release_document_email(order.id, flag)
        return False


def _cancel_claim_key(order: Order, document) -> str:
    """One claim per document. A receipt shares the settle path's key, so
    a staff cancel and ``settle_canceled_receipt`` exclude each other; every
    other document has a key of its own, by its kind and id."""

    if isinstance(document, Invoice):
        return receipt_claim_key(order.id)
    return f"mydata:cancel:{document._meta.model_name}:{document.pk}"


def cancel_registered_document(task, order: Order, document) -> bool:
    """Send ``CancelInvoice`` for a registered document issued in error.

    One cancel per document at a time: a claim (``cache.lock``,
    ``MYDATA_SETTLE_CLAIM_SECONDS``) is taken before the document is read
    again and held across the AADE call, so two confirmed clicks, or a
    staff cancel racing the automatic settle of a canceled order's
    receipt, never send ``CancelInvoice`` twice. A cancel that finds the
    claim taken sends nothing and returns False (staff can confirm again
    later); one that finds the document already canceled sends nothing
    and returns True. No row lock is held across the AADE call.
    """
    claim = cache.lock(
        _cancel_claim_key(order, document),
        timeout=settings.MYDATA_SETTLE_CLAIM_SECONDS,
    )
    if not claim.acquire():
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
        try:
            claim.release()
        except LockError:
            logger.warning(
                "myDATA cancellation of %s (order #%s) outlasted its claim",
                document.document_number,
                order.id,
            )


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

    if isinstance(document, Invoice) and (
        returned := return_documents.return_receipt_to_cancel_first(document)
    ):
        logger.warning(
            "myDATA cancellation of %s (order #%s) refused - return receipt "
            "%s names it",
            document.document_number,
            order.id,
            returned.return_number,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"{document.document_number} was not canceled in myDATA: "
                f"return receipt {returned.return_number} names it. Cancel "
                "the return receipt in myDATA first."
            ),
        )
        return False

    try:
        cancellation_mark = _cancel_at_aade(document)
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
                f"myDATA did not answer the cancellation of "
                f"{document.document_number}. Cancel it again: if myDATA "
                "canceled it already, that is recorded then."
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

    if cancellation_mark is None:
        # Integration disabled — treat as no-op success so the admin
        # action doesn't loop on retries.
        return True

    OrderHistory.log_note(
        order=order,
        note=f"{document.document_number} cancelled in myDATA "
        f"(cancellation MARK={cancellation_mark})",
    )
    return True


def _cancel_at_aade(document) -> int | None:
    """Cancel *document* at AADE and record it; the cancellation's MARK, or
    ``None`` when myDATA is off.

    A refusal may be AADE's answer to a second cancel, the first one's answer
    having been lost: the cancellation it holds is looked up and recorded,
    or the row would stay registered for good. The refusal is raised when it
    holds none, or does not list the document."""
    try:
        response = mydata.cancel_document(document)
    except MyDataValidationError as refusal:
        try:
            cancellation_mark = find_cancellation_mark(document)
        except MyDataNotListedError:
            raise refusal from None
        if cancellation_mark is None:
            raise
        record_cancellation(document, cancellation_mark=cancellation_mark)
        return cancellation_mark
    return None if response is None else response.cancellation_mark


@celery_app.task(
    name="order.tasks.cancel_mydata_invoice",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def cancel_mydata_invoice(self, order_id: int) -> bool:
    """Send a ``CancelInvoice`` for the order's registered receipt.

    Only for a receipt issued in error, and only from the admin action:
    a sale that did not happen is undone by a credit document, never by
    cancelling the receipt. Fails fast when there is no MARK.
    """
    try:
        order = Order.objects.select_related("user").get(id=order_id)
    except Order.DoesNotExist:
        logger.error(
            "Could not cancel myDATA receipt - Order #%s not found", order_id
        )
        return False
    invoice = getattr(order, "invoice", None)
    if invoice is None:
        return False
    return cancel_registered_document(self, order, invoice)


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
