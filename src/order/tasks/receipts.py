"""The order's retail receipt: issuing it, and emailing its PDF.

The email reservation (``reserve_document_email`` and its release) is
here too: a credit document's email is reserved the same way
(``order.tasks.credit_receipts``).
"""

import logging

from django.db import transaction

from core import celery_app
from core.monitored_task import MonitoredTask
from emails import send as email_send
from emails.transport import Attachment
from order.accounting.invoicing import generate_invoice
from order.accounting.mydata import config as mydata_config
from order.accounting.receipt_rules import (
    ReceiptDeferred,
    ReceiptNotIssuable,
)
from order.models import Order, OrderHistory
from order.tasks import mydata as mydata_tasks
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)


RECEIPT_DEFERRED_FLAG = "receipt_deferred"


def set_receipt_deferred(order_id: int, deferred: bool) -> None:
    """Record, or clear, that the order's receipt waits for a refund claim
    still PENDING (``order.accounting.receipt_rules.ReceiptDeferred``)."""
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

    tenant_celery.dispatch_on_commit(
        mydata_tasks.send_invoice_to_mydata, [order_id]
    )
    return True


INVOICE_EMAIL_SENT_FLAG = "invoice_email_sent"


def reserve_document_email(order_id: int, flag: str) -> bool:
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


def release_document_email(order_id: int, flag: str) -> None:
    """Clear a document email's reservation on permanent failure."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if order is None or not order.metadata:
            return
        if order.metadata.pop(flag, None) is not None:
            order.save(update_fields=["metadata"])


def send_document_email(document, *, is_credit: bool) -> bool:
    """Email the document's PDF to the buyer; whether it went out."""
    # ``storage.open`` works for both S3 and FileSystem — streams
    # from S3 in prod, opens the file in dev. ``.read()`` is fine
    # at these sizes (≤ ~50kB typical).
    with document.document_file.open("rb") as fh:
        pdf_bytes = fh.read()
    deliveries = email_send.send_email(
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
    return email_send.was_sent(deliveries)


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
            not reserve_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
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

            release_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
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
            release_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
            logger.info(
                "Receipt email for order #%s not sent: the receipt is not "
                "for the customer now",
                order_id,
            )
            return False

        if not send_document_email(invoice, is_credit=False):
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
        release_document_email(order_id, INVOICE_EMAIL_SENT_FLAG)
        return False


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
        tenant_celery.dispatch_on_commit(generate_order_invoice, [order_id])
