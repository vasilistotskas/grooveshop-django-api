"""The return receipt (myDATA 10.2) of a parcel that came back: its issue, its
submission, and closing the movement of the receipt it returns.
"""

import logging
from datetime import datetime
from typing import Any

from django.conf import settings
from django.core import cache as django_cache
from django.db import transaction
from django.utils import timezone
from redis.exceptions import LockError

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from order.accounting.movement import sends_without_an_answer
from order.accounting.mydata import (
    MyDataAuthError,
    MyDataTransportError,
    MyDataValidationError,
)
from order.accounting.mydata import config as mydata_config
from order.accounting.mydata import lookup as mydata_lookup
from order.accounting.mydata.delivery_return import confirm_delivery_return
from order.accounting.mydata.types import (
    ERROR_DUPLICATE_UID,
    ERROR_ISSUE_DATE_NOT_TODAY,
    ERROR_MOVEMENT_COMPLETED,
    ERROR_NO_ANSWER,
    ERROR_RECEIPT_CANCELED,
    ERRORS_COURIER_HAS_NOT_DECLARED,
    MarkLookup,
)
from order.accounting.return_documents import create_return_receipt
from order.models.history import OrderHistory
from order.models.invoice import MyDataStatus
from order.models.return_receipt import ReturnReceipt
from tenant import celery as tenant_celery
lazy from order.tasks import credit_receipts as credit_tasks
lazy from order.tasks import mydata as mydata_tasks

logger = logging.getLogger(__name__)


@celery_app.task(
    name="order.tasks.issue_return_receipt",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=5,
    retry_backoff=True,
    retry_jitter=True,
)
def issue_return_receipt(order_id: int, by_staff: bool = False) -> int | None:
    """Issue the return receipt of the order's parcel and take up whatever of
    it is unfinished: its submission, then closing the movement.

    Dispatched by every trigger (``order.accounting.return_documents``) and
    by staff from the order, who correct what AADE refused and press again.
    Idempotent: with the receipt registered and the movement closed it does
    nothing. Returns the receipt's id, ``None`` when none is owed.
    """
    receipt = create_return_receipt(order_id, by_staff=by_staff)
    if receipt is None:
        return None
    if receipt.mydata_mark is None:
        tenant_celery.dispatch_on_commit(
            send_return_receipt_to_mydata, [receipt.pk]
        )
    elif receipt.movement_closed_at is None:
        tenant_celery.dispatch_on_commit(close_returned_movement, [receipt.pk])
    return receipt.pk


@celery_app.task(
    name="order.tasks.send_return_receipt_to_mydata",
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    default_retry_delay=120,
)
def send_return_receipt_to_mydata(self, receipt_id: int) -> bool:
    """Submit one return receipt (10.2) to AADE myDATA, like every other
    document (``submit_document_to_mydata``: retried under the same uid, a
    refusal recorded on the row and in the order's notes). Its registration
    asks for the movement to be closed.

    Closing waits for the registration, so a refused return receipt leaves
    the movement open in myDATA, where the goods still are on their way for
    all AADE knows. One whose retail receipt was canceled in myDATA
    meanwhile is withdrawn instead (:func:`_withdraw`).

    The claim of the retail receipt's cancel is held from the read of the
    rows across the send, so AADE never gets the two at once: whichever runs
    second sees what the first did. While a cancel holds it this is retried,
    then left to the sweep."""
    order_id = (
        ReturnReceipt.objects.filter(pk=receipt_id)
        .values_list("order_id", flat=True)
        .first()
    )
    if order_id is None:
        logger.error(
            "Could not submit return receipt to myDATA - #%s not found",
            receipt_id,
        )
        return False
    claim = django_cache.cache.lock(
        credit_tasks.receipt_claim_key(order_id),
        timeout=settings.MYDATA_SETTLE_CLAIM_SECONDS,
    )
    if not claim.acquire():
        if self.request.retries < self.max_retries:
            raise self.retry()
        return False
    try:
        return _send_return_receipt(self, receipt_id)
    finally:
        try:
            claim.release()
        except LockError:
            logger.warning(
                "Sending return receipt #%s outlasted its claim", receipt_id
            )


def _send_return_receipt(task: Any, receipt_id: int) -> bool:
    receipt = ReturnReceipt.objects.select_related("order", "invoice").get(
        pk=receipt_id
    )
    if receipt.mydata_mark is None and not _receipt_stands(receipt):
        if not _withdraw(receipt):
            return False
    elif receipt.mydata_mark is None:
        response = mydata_tasks.submit_document_to_mydata(
            task, receipt.order, receipt
        )
        if response is None:
            return False
        OrderHistory.log_note(
            order=receipt.order,
            note=(
                f"Return receipt {receipt.return_number} registered with "
                f"myDATA (MARK={response.invoice_mark}, for the parcel of "
                f"receipt {receipt.invoice.invoice_number})"
            ),
        )
    tenant_celery.dispatch_on_commit(close_returned_movement, [receipt_id])
    return True


@celery_app.task(
    name="order.tasks.close_returned_movement",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=5,
    retry_backoff=True,
    retry_jitter=True,
)
def close_returned_movement(receipt_id: int) -> str:
    """Declare to AADE that the movement of a returned parcel's receipt is
    over (``ConfirmDeliveryReturn``), once its return receipt is registered.
    Returns what became of it.

    AADE takes it only after the courier declared the failed delivery. Until
    then it answers 827 or 828, and the sweep asks again every
    ``MYDATA_RETURN_CLOSE_RETRY_HOURS``. An answer that the movement is
    completed already (826) is the end of it too: an earlier call whose
    answer was lost, or a close made outside the platform. The return
    receipt never closes the movement by itself (AADE's sandbox, 2026-12-23).

    One call per movement at a time: a claim (``cache.lock``,
    ``MYDATA_SETTLE_CLAIM_SECONDS``) is held from the read of the row across
    the call, as when a canceled order's receipt is settled.
    """
    claim = django_cache.cache.lock(
        f"mydata:close_returned_movement:{receipt_id}",
        timeout=settings.MYDATA_SETTLE_CLAIM_SECONDS,
    )
    if not claim.acquire():
        return "closing_elsewhere"
    try:
        return _close_returned_movement(receipt_id)
    finally:
        try:
            claim.release()
        except LockError:
            logger.warning(
                "Closing the movement of return receipt #%s outlasted its "
                "claim",
                receipt_id,
            )


def _close_returned_movement(receipt_id: int) -> str:
    receipt = (
        ReturnReceipt.objects.movement_open()
        .select_related("order", "invoice")
        .filter(pk=receipt_id)
        .first()
    )
    if receipt is None:
        return "nothing_to_close"
    config = mydata_config.load_config()
    if not config.is_ready():
        return "mydata_not_ready"
    number = receipt.invoice.invoice_number
    if not _receipt_stands(receipt):
        return _record_refusal(
            receipt,
            MyDataValidationError(
                "the receipt was canceled in myDATA, so it has no movement "
                "to close",
                code=ERROR_RECEIPT_CANCELED,
            ),
        )
    try:
        if not receipt.invoice.mydata_qr_url:
            mydata_lookup.recover_qr_url(receipt.invoice)
        response = confirm_delivery_return(receipt.invoice, config)
    except MyDataTransportError as exc:
        _record_answer(receipt, code=ERROR_NO_ANSWER, message=exc.message)
        raise
    except (MyDataAuthError, MyDataValidationError) as exc:
        if exc.code == ERROR_MOVEMENT_COMPLETED:
            _record_closed(receipt, mark=None)
            OrderHistory.log_note(
                order=receipt.order,
                note=(
                    f"The movement of receipt {number} was closed in myDATA "
                    "already when its return was declared (826)."
                ),
            )
            return "closed_already"
        return _record_refusal(receipt, exc)
    _record_closed(receipt, mark=response.delivery_return_mark)
    OrderHistory.log_note(
        order=receipt.order,
        note=(
            f"The movement of receipt {number} is closed in myDATA: the "
            f"parcel is back (MARK={response.delivery_return_mark})"
        ),
    )
    return "closed"


def _receipt_stands(receipt: ReturnReceipt) -> bool:
    """Whether AADE still holds the retail receipt that *receipt* names."""
    return receipt.invoice.mydata_status == MyDataStatus.CONFIRMED


def _withdraw(receipt: ReturnReceipt) -> bool:
    """The retail receipt *receipt* names was canceled in myDATA before this
    one was registered: it is never sent, and is closed as canceled, its
    number used. Returns whether AADE holds it after all.

    A send of it that AADE did not answer may have registered it, so its MARK
    is looked up first. Found, it stands until staff cancel it (closing its
    movement says so); not decided yet, the sweep asks again. One AADE says
    it holds (228) is never withdrawn on a lookup that finds nothing."""
    if ReturnReceipt.objects.held_by_aade().filter(pk=receipt.pk).exists():
        asked_at = timezone.now()
        try:
            verdict = mydata_lookup.look_up_mark(receipt)
        except MyDataAuthError:
            verdict = MarkLookup.UNKNOWN
        if verdict is MarkLookup.FOUND:
            return True
        deadline = receipt.mydata_send_deadline
        if (
            verdict is MarkLookup.UNKNOWN
            or receipt.mydata_error_code == ERROR_DUPLICATE_UID
            or (deadline is not None and asked_at < deadline)
        ):
            # To the back of the sweep.
            receipt.save(update_fields=["updated_at"])
            return False
    number = receipt.invoice.invoice_number
    with transaction.atomic():
        locked = (
            ReturnReceipt.objects.live()
            .select_for_update()
            .filter(pk=receipt.pk, mydata_mark__isnull=True)
            .first()
        )
        if locked is None:
            return False
        locked.mydata_status = MyDataStatus.CANCELED
        locked.mydata_error_code = ERROR_RECEIPT_CANCELED
        locked.mydata_error_message = (
            f"Never sent: receipt {number} was canceled in myDATA first."
        )
        locked.mydata_unanswered_since = None
        locked.save(
            update_fields=[
                "mydata_status",
                "mydata_error_code",
                "mydata_error_message",
                "mydata_unanswered_since",
                "updated_at",
            ]
        )
        OrderHistory.log_note(
            order=receipt.order,
            note=(
                f"Return receipt {receipt.return_number} was not sent to "
                f"myDATA: receipt {number}, whose parcel it returns, was "
                "canceled there first."
            ),
        )
    return False


def _record_refusal(
    receipt: ReturnReceipt, exc: MyDataAuthError | MyDataValidationError
) -> str:
    """AADE did not close the movement. Staff are told once per answer, not
    at every sweep that gets it again."""
    waiting = exc.code in ERRORS_COURIER_HAS_NOT_DECLARED
    told_before = receipt.movement_close_code == exc.code[:10]
    _record_answer(receipt, code=exc.code, message=exc.message)
    if waiting:
        logger.info(
            "The movement of return receipt %s waits for its courier: %s %s",
            receipt.return_number,
            exc.code,
            exc.message,
        )
    else:
        logger.error(
            "myDATA refused to close the movement of return receipt %s: %s %s",
            receipt.return_number,
            exc.code,
            exc.message,
        )
    if not told_before:
        number = receipt.invoice.invoice_number
        if waiting:
            what_next = (
                "The courier has not declared the failed delivery in myDATA "
                "yet. It is asked again automatically."
            )
        elif exc.code == ERROR_RECEIPT_CANCELED:
            what_next = (
                f"Cancel return receipt {receipt.return_number} in myDATA "
                "too, from its own page under Return Receipts."
            )
        else:
            what_next = (
                "It is not asked again automatically. Once the reason is "
                'dealt with, press "Record returned parcel (myDATA)".'
            )
        OrderHistory.log_note(
            order=receipt.order,
            note=(
                f"myDATA did not close the movement of receipt {number}: "
                f"{exc.code} {exc.message}. {what_next}"
            ),
        )
    return "waiting_for_the_courier" if waiting else "refused"


def _record_answer(receipt: ReturnReceipt, *, code: str, message: str) -> None:
    """Write AADE's answer on the row. A movement closed meanwhile (by a run
    whose claim had expired) keeps its close. Saved, never ``update()``: the
    dashboard's counters are cleared by the model's signal."""
    _save_while_open(
        receipt,
        movement_close_asked_at=timezone.now(),
        movement_close_code=code[:10],
        movement_close_message=message,
    )


def _record_closed(receipt: ReturnReceipt, *, mark: int | None) -> None:
    now = timezone.now()
    _save_while_open(
        receipt,
        movement_closed_at=now,
        movement_close_mark=mark,
        movement_close_asked_at=now,
        movement_close_code="",
        movement_close_message="",
    )


def _save_while_open(receipt: ReturnReceipt, **values: Any) -> None:
    with transaction.atomic():
        locked = (
            ReturnReceipt.objects.movement_open()
            .select_for_update()
            .filter(pk=receipt.pk)
            .first()
        )
        if locked is None:
            return
        for field, value in values.items():
            setattr(locked, field, value)
        locked.save(update_fields=[*values, "updated_at"])


@celery_app.task(
    name="order.tasks.cancel_mydata_return",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def cancel_mydata_return(self, receipt_id: int) -> bool:
    """Send a ``CancelInvoice`` for a return receipt issued in error (admin
    only). Staff may then issue another."""
    receipt = (
        ReturnReceipt.objects.select_related("order")
        .filter(pk=receipt_id)
        .first()
    )
    if receipt is None:
        return False
    return mydata_tasks.cancel_registered_document(self, receipt.order, receipt)


def queue_unfinished_returns(*, untouched_since: datetime, batch: int) -> int:
    """Queue what is unfinished of the store's return receipts, for the
    ``retry_receipts_with_mydata`` sweep; how many were queued.

    A receipt AADE may hold without having answered, by the rule every
    document follows (``movement.sends_without_an_answer``), and one created
    but never sent (its worker stopped in between), are sent. So is one AADE
    refused for its issue date alone (238: built before midnight and read
    after, or sent with the date of an earlier send): it is dated anew. A
    movement still open is asked about again
    (``ReturnReceiptQuerySet.close_to_ask``).
    """
    untouched = ReturnReceipt.objects.filter(updated_at__lte=untouched_since)
    to_send = list(
        (
            sends_without_an_answer(untouched)
            | untouched.filter(mydata_status=MyDataStatus.NOT_SENT)
            | untouched.filter(
                mydata_status=MyDataStatus.REJECTED,
                mydata_error_code=ERROR_ISSUE_DATE_NOT_TODAY,
            )
        )
        .order_by("updated_at", "id")
        .values_list("pk", flat=True)[:batch]
    )
    to_close = list(
        ReturnReceipt.objects.close_to_ask(at=timezone.now())
        .order_by("updated_at", "id")
        .values_list("pk", flat=True)[:batch]
    )
    for receipt_id in to_send:
        tenant_celery.dispatch_on_commit(
            send_return_receipt_to_mydata, [receipt_id]
        )
    for receipt_id in to_close:
        tenant_celery.dispatch_on_commit(close_returned_movement, [receipt_id])
    return len(to_send) + len(to_close)
