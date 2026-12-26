"""What follows a refund or a cancel on the order's documents: settling the
receipt of an order canceled before its parcel left, and issuing and
emailing its retail credit documents.
"""

import logging

from django.conf import settings
from django.core import cache as django_cache
from django.db import transaction
from django.utils import timezone
from redis.exceptions import LockError

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from order.accounting import credit_documents, mydata, return_documents
from order.accounting.movement import sends_without_an_answer
from order.accounting.mydata import (
    MyDataAuthError,
    MyDataNotListedError,
    MyDataValidationError,
)
from order.accounting.mydata.lookup import find_cancellation_mark
from order.accounting.mydata.persistence import record_cancellation
from order.accounting.mydata.types import ERROR_MARK_NOT_FOUND
from order.accounting.receipt_render import render_credit_pdf
from order.communications.due import registered_credits
from order.communications.email_claim import EmailClaim, OrderMark
from order.models import Order, OrderHistory, RetailCredit
from order.models.invoice import Invoice, MyDataStatus
from order.tasks import mydata as mydata_tasks
from order.tasks import receipts as receipt_tasks
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)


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
    (``receipt_rules.hold_receipt_for_cancel``), once the courier answered the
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
    claim = django_cache.cache.lock(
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
        tenant_celery.dispatch_on_commit(issue_pending_credits, [order.id])
        # The parcel the courier did not stop may be back already.
        return_documents.request_return_receipt(order.id)
        if current.mydata_mark:
            # It stands, so it reaches the customer (``awaits_the_parcel``).
            tenant_celery.dispatch_on_commit(
                receipt_tasks.send_invoice_email, [order.id]
            )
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
            tenant_celery.dispatch_on_commit(
                mydata_tasks.send_invoice_to_mydata, [order.id]
            )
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
        tenant_celery.dispatch_on_commit(
            mydata_tasks.send_credit_to_mydata, [credit_id]
        )
    return pending


def credit_email_mark(credit_id: int) -> OrderMark:
    return OrderMark(
        f"credit_email_sent_{credit_id}",
        pk__in=RetailCredit.objects.filter(pk=credit_id).values("order"),
    )


@celery_app.task(
    name="order.tasks.send_credit_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_credit_email(self, credit_id: int, again: bool = False) -> bool:
    """Render a registered credit document's PDF and email it to the buyer,
    once per credit (``order.communications.email_claim``), and once more each
    time staff ask for it (*again*, ``order.communications.send_again``).
    """

    claim = EmailClaim(
        self,
        credit_email_mark(credit_id),
        email_type="order.credit_issued",
        about=f"email of credit #{credit_id}",
        again=again,
        due=lambda order: registered_credits().filter(pk=credit_id).exists(),
    )
    try:
        credit = RetailCredit.objects.select_related(
            "order", "order__user", "order__country", "invoice"
        ).get(pk=credit_id)
        order = credit.order
        claim.which = credit.credit_number
        if not claim.take():
            return True
        # Rendered here, after the MARK landed, so the PDF carries it and
        # AADE's QR. Only once: every later send carries the document the
        # customer was given.
        if not credit.has_document():
            render_credit_pdf(credit)
        if not claim.settle(
            receipt_tasks.send_document_email(
                credit, is_credit=True, again=again
            )
        ):
            return True
        claim.note(
            order,
            f"Credit receipt {credit.credit_number} emailed to {order.email}",
        )
        return True
    except RetailCredit.DoesNotExist:
        logger.error(
            "Could not send credit email - credit #%s not found", credit_id
        )
        return False
    except Exception as e:
        logger.exception(
            "Error sending credit email for credit #%s",
            credit_id,
            extra={"credit_id": credit_id, "error": str(e)},
        )
        return claim.failed(e)
