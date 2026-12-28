"""The order's retail receipt: issuing it, and emailing its PDF."""

import logging
from typing import Any

from celery.exceptions import Retry
from django.db import transaction
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from core import celery_app
from core.monitored_task import MonitoredTask
from core.utils.i18n import store_language
from emails import send as email_send
from emails.transport import Attachment
from order.accounting import open_cancel
from order.accounting.invoicing import generate_invoice
from order.accounting.mydata import config as mydata_config
from order.accounting.receipt_rules import (
    ReceiptDeferred,
    ReceiptNotIssuable,
    canceled_receipt,
    receipt_blockers,
    receipt_refusal,
    replacement_refusal,
)
from order.communications.email_claim import EmailClaim, OrderMark
from order.models import Order, OrderHistory
from order.models.invoice import Invoice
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
    A receipt that staff canceled in myDATA is not replaced by this: only
    staff ask for another (:func:`issue_receipt_for_staff`).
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


def issue_receipt_for_staff(order: Order, *, user: Any = None) -> str | None:
    """Staff (*user*) press "Issue receipt" on *order*: its receipt is issued,
    or sent again when myDATA has not registered it. One that was canceled in
    myDATA is set aside, and another takes its place; nothing but this does
    that. Returns why no receipt is on its way now, for staff to read, or
    ``None`` when one is.

    Judged and written in one step under the order's lock: of two who press at
    once, the second finds the first one's work, and a refund is either taken
    off the new receipt or finds it issued."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        receipt = Invoice.objects.of(order)
        canceled = canceled_receipt(order)
        if canceled is None and receipt is not None and receipt.mydata_mark:
            return open_cancel.why_wait(receipt) or _(
                "Order #%(order_id)s has receipt %(receipt)s already, "
                "registered in myDATA."
            ) % {"order_id": order.pk, "receipt": receipt.invoice_number}
        why = (
            receipt_refusal(order, receipt)
            if canceled is None
            else replacement_refusal(order, canceled)
        )
        if why is not None:
            return why
        if canceled is None and receipt is not None:
            tenant_celery.dispatch_on_commit(generate_order_invoice, [order.pk])
            return None
        blockers = receipt_blockers(order)
        # Deciding the refunds left undecided may show the order refunded in
        # full: asked again, as generate_invoice does after it allocates.
        if not blockers and (why := receipt_refusal(order)) is not None:
            return why
        if canceled is not None:
            _set_aside(order, canceled, user)
        if blockers:
            set_receipt_deferred(order.pk, True)
            return _(
                "The receipt of order #%(order_id)s is deferred: it "
                "waits for %(blockers)s to be settled, and is "
                "issued by itself once it is."
            ) % {"order_id": order.pk, "blockers": blockers}
        tenant_celery.dispatch_on_commit(generate_order_invoice, [order.pk])
    return None


def _set_aside(order: Order, canceled: Invoice, user: Any) -> None:
    """Another receipt takes the place of the *canceled* one, whose row stays.
    The new one is emailed as well. *order* is locked by the caller."""
    canceled.superseded_at = timezone.now()
    canceled.save(update_fields=["superseded_at", "updated_at"])
    order.refresh_from_db(fields=["metadata"])
    OrderMark(INVOICE_EMAIL_SENT_FLAG, pk=order.pk).start_over(order)
    with translation.override(store_language()):
        said = [
            _(
                "Receipt %(receipt)s was canceled in myDATA, and staff asked "
                "for another in its place."
            )
            % {"receipt": canceled.invoice_number}
        ]
        if order.shipped_at is not None and canceled.movement:
            said.append(
                _(
                    "The movement of the goods stays without a document: "
                    "none can be issued after it."
                )
            )
        if order.shipped_at is not None and _left_in_an_earlier_month(order):
            said.append(
                _(
                    "The VAT of the sale is due for the period the parcel left "
                    "(%(date)s). If the new receipt is in a later VAT period, "
                    "leave its VAT out of the return of that period, and keep "
                    "it in the return of the period the parcel left."
                )
                % {"date": date_format(timezone.localtime(order.shipped_at))}
            )
        OrderHistory.log_note(order=order, note=" ".join(said), user=user)


def _left_in_an_earlier_month(order: Order) -> bool:
    left, today = timezone.localtime(order.shipped_at), timezone.localdate()
    return (left.year, left.month) < (today.year, today.month)


def send_document_email(
    document, *, is_credit: bool, again: bool
) -> list[email_send.Delivery]:
    """Email the document's PDF to the buyer. Sent *again*, it is the document
    already issued: the stored file, with its number and MARK. The email says
    so and the file carries no "copy" mark: law 4308/2014 has the seller hand
    the customer a counterpart of the document (art. 12(1)) and lists no such
    mark among what it carries (art. 12(2))."""
    # ``storage.open`` works for both S3 and FileSystem — streams
    # from S3 in prod, opens the file in dev. ``.read()`` is fine
    # at these sizes (≤ ~50kB typical).
    with document.document_file.open("rb") as fh:
        pdf_bytes = fh.read()
    return email_send.send_email(
        "order.credit_issued" if is_credit else "order.receipt_issued",
        document,
        attachments=[
            Attachment(
                filename=f"{document.document_number}.pdf",
                content=pdf_bytes,
                mimetype="application/pdf",
            )
        ],
        again=again,
    )


@celery_app.task(
    name="order.tasks.send_invoice_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_invoice_email(self, order_id: int, asked_for: str = "") -> bool:
    """Email the registered retail receipt's PDF to the buyer, once
    (``order.communications.email_claim``), and once more each time staff ask
    for it (*asked_for*, ``order.communications.send_again``).

    Chained from ``send_invoice_to_mydata`` once the MARK is persisted and
    the PDF carries it.
    """
    claim = EmailClaim(
        self,
        OrderMark(INVOICE_EMAIL_SENT_FLAG, pk=order_id),
        email_type="order.receipt_issued",
        about=f"receipt email of order #{order_id}",
        asked_for=asked_for,
        # Judged below, with the wait for its PDF.
        due=lambda order: True,
    )
    try:
        # Judged and taken in one step, under the order's lock, which whoever
        # sends the parcel or cancels the order takes. The receipt may wait
        # for its parcel (a canceled order's set aside under the cancel's
        # lock, a movement receipt before the pickup) or have been canceled in
        # myDATA since this was queued. Whoever makes it deliverable queues
        # the email again, and that task must not find this one still has it.
        with transaction.atomic():
            order = Order.objects.select_for_update().get(id=order_id)
            invoice = order.invoice
            if invoice is not None:
                claim.which = invoice.invoice_number
            # A row with no PDF is recoverable, so retry rather than give
            # up on the first look: the registration clears the PDF
            # rendered before it (it prints no MARK) until its re-render
            # stores the registered one.
            waits_for_pdf = (
                invoice is not None
                and not invoice.has_document()
                and self.request.retries < self.max_retries
            )
            due = invoice is not None and invoice.is_deliverable()
            if not (due or waits_for_pdf):
                claim.not_due()
            elif claim.take() is None:
                return True

        if waits_for_pdf:
            logger.warning(
                "Receipt PDF for order #%s is not ready — retrying", order_id
            )
            claim.retry(countdown=self.default_retry_delay)

        if invoice is None or not invoice.has_document():
            logger.error(
                "Receipt email abandoned for order #%s — no PDF after %s "
                "attempt(s); the receipt needs regenerating by hand",
                order_id,
                self.request.retries + 1,
            )
            return False

        if not due:
            logger.info(
                "Receipt email for order #%s not sent: the receipt is not "
                "for the customer now",
                order_id,
            )
            return False

        if not claim.settle(
            send_document_email(invoice, is_credit=False, again=claim.again),
            lambda to: f"Receipt {invoice.invoice_number} emailed to {to}",
        ):
            return True

        logger.info(
            "Receipt email sent for order #%s (%s)",
            order.id,
            invoice.invoice_number,
        )
        return True

    except Order.DoesNotExist:
        logger.error(
            "Could not send receipt email - Order #%s not found", order_id
        )
        return False

    except Retry:
        raise

    except Exception as e:
        logger.exception(
            "Error sending receipt email for order #%s",
            order_id,
            extra={"order_id": order_id, "error": str(e)},
        )
        return claim.failed(e)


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
