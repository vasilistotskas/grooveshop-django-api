"""What follows a refund or a cancel on the order's documents: settling the
receipt of an order canceled before its parcel left, and issuing and
emailing its retail credit documents.
"""

import logging
from typing import Any, assert_never

from django.db import transaction
from django.utils.translation import gettext as _

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from order.accounting import (
    cancel_claim,
    credit_documents,
    mydata,
    open_cancel,
    return_documents,
)
from order.accounting.movement import sends_without_an_answer
from order.accounting.mydata import (
    MyDataAuthError,
    MyDataDocumentInForce,
    MyDataNotListedError,
    MyDataValidationError,
)
from order.accounting.mydata.types import (
    ERROR_MARK_NOT_FOUND,
    Canceled,
    CancelNotKnown,
    NotCanceled,
)
from order.accounting.receipt_render import render_credit_pdf
from order.communications.due import registered_credits
from order.communications.email_claim import EmailClaim, OrderMark
from order.models import Order, OrderHistory, RetailCredit
from order.models.invoice import Invoice, MyDataStatus
from order.models.return_receipt import ReturnReceipt
from order.tasks import mydata as mydata_tasks
from order.tasks import receipts as receipt_tasks
from order.tasks import returns as return_tasks
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)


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

    So does a receipt that has another document in force (a return receipt:
    ``MyDataDocumentInForce``). Beside it only
    AADE refusing the cancel (``MyDataValidationError``) sends the
    receipt the credit path as well, with the reason in an order note;
    unless the refusal is a 301 and AADE does not list the receipt either:
    the store's credentials do not reach it, and it is held for staff
    (``open_cancel.hold_for_staff``), with one note, out of the sweep.
    Credentials AADE refuses, or a listing without the receipt, keep it set
    aside: the sweep asks for ``MYDATA_CANCEL_ASK_HOURS`` from the first
    question that failed, then it is held for staff as well. No answer from
    AADE (``MyDataTransportError``, a ``ConnectionError``) is retried here,
    then by ``retry_receipts_with_mydata``. Before any receipt goes the
    credit path AADE is asked whether it already holds a cancellation (a
    cancel whose answer was lost), so a receipt is never both canceled and
    credited. A receipt not registered yet waits for its
    MARK, whose arrival queues this again (``send_invoice_to_mydata``); one
    AADE refused waits for staff to correct and send it, and they are told.

    One settle per receipt at a time: the cancel's receiver, the courier's
    answer and the sweep may each queue it, and a claim
    (``cancel_claim.receipt_claim``) is held from the read
    of the state, under the order's and the receipt's row locks, across
    the AADE calls, so a second run returns at once instead of sending
    ``CancelInvoice`` again and leaving AADE's "already canceled" error
    on the receipt. A claim that outlives a dead worker expires, and the
    run after it finds the cancellation AADE recorded
    (``mydata.decide_cancel``). Shipping never waits on any of it.
    Returns what became of the receipt.
    """
    claim = cancel_claim.receipt_claim(order_id)
    if not cancel_claim.take(claim, order_id):
        return "settling_elsewhere"
    try:
        return _settle_canceled_receipt(order_id)
    finally:
        cancel_claim.give_up(claim)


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
            # Its order's note told staff; they settle it.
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
        except MyDataDocumentInForce as exc:
            # A return receipt says that its parcel left and came back.
            return _credit_receipt_instead(
                order,
                invoice,
                "another document of it is in force there ("
                + ", ".join(each.document_number for each in exc.documents)
                + ")",
            )
        except MyDataValidationError as exc:
            try:
                outcome = _credit_receipt_instead(
                    order,
                    invoice,
                    f"myDATA refused to cancel it: {exc.code} {exc.message}",
                )
            except MyDataNotListedError:
                if exc.code != ERROR_MARK_NOT_FOUND:
                    raise
                return open_cancel.hold_for_staff(
                    invoice,
                    "myDATA answers it with 301 (not found) and does not list "
                    "the receipt for the store's current credentials",
                )
            if outcome == "credited":
                logger.error(
                    "myDATA refused to cancel receipt %s of canceled order "
                    "#%s: %s",
                    invoice.invoice_number,
                    order_id,
                    exc,
                )
            return outcome
    except MyDataNotListedError:
        return open_cancel.ask_later_or_hold(invoice, open_cancel.NOT_LISTED)
    except MyDataAuthError:
        return open_cancel.ask_later_or_hold(
            invoice, open_cancel.CREDENTIALS_REFUSED
        )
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
    told why. While it is not known whether AADE made a cancel it stays set
    aside, and the sweep settles it again. Raises ``MyDataTransportError``
    when AADE cannot be asked, for a retry of the same."""

    if not invoice.mydata_mark:
        return _release_to_credit(order, invoice, reason)
    verdict = mydata.decide_cancel(invoice)
    match verdict:
        case Canceled():
            OrderHistory.log_note(
                order=order,
                note=(
                    f"Receipt {invoice.invoice_number} was already canceled "
                    f"in myDATA ({verdict.proof}); no credit document is "
                    "issued."
                ),
            )
            return "canceled"
        case CancelNotKnown():
            return "cancel_not_known"
        case NotCanceled():
            return _release_to_credit(order, invoice, reason)
        case _:
            assert_never(verdict)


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


def go_on_with(document: Any) -> None:
    """A cancel of *document* ended, and it is known what stands: what waited
    for that goes on (``order.accounting.open_cancel``). Each asks for itself
    whether it is owed, so nothing is done twice. What AADE never had of a
    receipt that is canceled is withdrawn with it. The sweep takes up what was
    created and not sent of one that stands."""
    document = type(document)._default_manager.get(pk=document.pk)
    if document.has_open_cancel():
        return
    stands = document.mydata_status == MyDataStatus.CONFIRMED
    match document:
        case RetailCredit() if stands:
            tenant_celery.dispatch_on_commit(send_credit_email, [document.pk])
        case Invoice() if stands:
            credit_documents.request_credit_documents(document.order_id)
            return_documents.request_return_receipt(document.order_id)
            tenant_celery.dispatch_on_commit(
                receipt_tasks.send_invoice_email, [document.order_id]
            )
            # They waited for it as well (``due.registered_credits``).
            for credit_id in (
                registered_credits()
                .filter(invoice=document)
                .order_by("pk")
                .values_list("pk", flat=True)
            ):
                tenant_celery.dispatch_on_commit(send_credit_email, [credit_id])
        case Invoice() if document.mydata_status == MyDataStatus.CANCELED:
            for kind, send in (
                (RetailCredit, mydata_tasks.send_credit_to_mydata),
                (ReturnReceipt, return_tasks.send_return_receipt_to_mydata),
            ):
                for unsent in (
                    kind._default_manager.filter(
                        invoice=document, mydata_mark__isnull=True
                    )
                    .exclude(mydata_status=MyDataStatus.CANCELED)
                    .order_by("pk")
                    .values_list("pk", flat=True)
                ):
                    # Which withdraws it.
                    tenant_celery.dispatch_on_commit(send, [unsent])


def another_receipt(
    receipt: Invoice | None, shown_id: int | None
) -> str | None:
    """Why a press is not taken: the order's *receipt* is not the one that the
    window showed (*shown_id*), or ``None`` when it is."""
    if (receipt.pk if receipt is not None else None) == shown_id:
        return None
    if receipt is not None and shown_id is None:
        return _(
            "Nothing was done: the order has receipt %(receipt)s now, and had "
            "none when the window was opened. Open it again."
        ) % {"receipt": receipt.invoice_number}
    if receipt is None:
        return _(
            "Nothing was done: the receipt that the window showed is no longer "
            "the order's. Open it again."
        )
    return _(
        "Nothing was done: the order's receipt is now %(receipt)s, and the "
        "window showed another. Open it again."
    ) % {"receipt": receipt.invoice_number}


def issue_credits_for_staff(
    order: Order, *, receipt_id: int | None
) -> str | None:
    """Staff press "Issue credit documents" on *order*, in a window that showed
    them the receipt *receipt_id* (``None``: no receipt): of any other this does
    nothing. Of a receipt or a credit that was left to them (``open_cancel.hold_for_staff``) that says it stands,
    and a receipt set aside for its cancel is released. Returns why nothing is
    issued now, or ``None``: while a cancel of the receipt is open, a credit
    that stands is emailed once the receipt does (:func:`go_on_with`)."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        receipt = Invoice.objects.of(order)
        if (why := another_receipt(receipt, receipt_id)) is not None:
            return why
        if receipt is not None:
            documents = [
                receipt,
                *RetailCredit.objects.filter(invoice=receipt),
            ]
            stand = [
                document
                for document in documents
                if open_cancel.staff_say_it_stands(document)
            ]
            if receipt in stand and receipt.cancel_requested_at is not None:
                _release_to_credit(
                    order,
                    receipt,
                    "it could not be learned what stands there, and staff "
                    "issued its credit documents",
                )
            if (why := open_cancel.why_wait(receipt)) is not None:
                return why
            for document in stand:
                go_on_with(document)
        tenant_celery.dispatch_on_commit(issue_pending_credits, [order.pk])
    return None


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
def send_credit_email(self, credit_id: int, asked_for: str = "") -> bool:
    """Render a registered credit document's PDF and email it to the buyer,
    once per credit (``order.communications.email_claim``), and once more each
    time staff ask for it (*asked_for*, ``order.communications.send_again``).
    """

    claim = EmailClaim(
        self,
        credit_email_mark(credit_id),
        email_type="order.credit_issued",
        about=f"email of credit #{credit_id}",
        asked_for=asked_for,
        # Judged below: the first send too, which the claim does not judge.
        due=lambda order: True,
    )
    try:
        credit = RetailCredit.objects.select_related("invoice").get(
            pk=credit_id
        )
        claim.which = credit.credit_number
        with transaction.atomic():
            Order.objects.select_for_update().get(pk=credit.order_id)
            if not registered_credits().filter(pk=credit_id).exists():
                # Canceled in myDATA since this was queued, or a cancel of it
                # or of its receipt is open: queued again if that one stands
                # (:func:`go_on_with`).
                claim.not_due()
                return False
            order = claim.take()
        if order is None:
            return True
        credit.order = order
        # Rendered here, after the MARK landed, so the PDF carries it and
        # AADE's QR. Only once: every later send carries the document the
        # customer was given.
        if not credit.has_document():
            render_credit_pdf(credit)
        claim.settle(
            receipt_tasks.send_document_email(
                credit, is_credit=True, again=claim.again
            ),
            lambda to: f"Credit receipt {credit.credit_number} emailed to {to}",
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
