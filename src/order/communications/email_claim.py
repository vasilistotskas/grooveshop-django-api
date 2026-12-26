"""Which task is sending an order's email, so that it is sent once and not
lost with the task that was sending it.

One email can be asked for by several tasks at once (an order shipped as its
tracking number lands), and one task can run several times: its retries, a
message delivered again after its worker was killed, the sweep's copy of a
publish (``docs/deferred-dispatch.md``). The email's mark
(:class:`EmailMark`) says who has it: nobody, the task whose id it holds, or
:data:`SENT`. A task sends only under its own id, on every try, and gives
back only its own (:class:`EmailClaim`).

A worker killed while it sends leaves its id behind, and the copy the broker
delivers again carries that id, so it goes on. The mail pipeline then sends
nothing if the first copy's send was logged (``emails.log.delivering``). A
worker killed after the mail server took the message and before that was
logged makes the email go out twice, except through Resend, which drops the
repeat (the delivery is its idempotency key). That is chosen over the other
way out, a customer who is never told.
"""

from __future__ import annotations

import logging
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, Final, Literal, NoReturn, override

from celery.exceptions import Retry
from django.conf import settings
from django.db import Error, transaction
from django.db.models import QuerySet
from django.utils import timezone

from core.retry import TRANSIENT_DB_ERRORS
from emails import send as email_send
from emails.status import Status
from order.lifecycle.confirmation import CONFIRMATION_EMAIL_SENT_AT_KEY
from order.models import (
    Order,
    OrderHistory,
    PaymentTransaction,
    RefundNotification,
)
from tenant.models import DeferredDispatch

logger = logging.getLogger(__name__)

#: The mark of an email that went out, or that the store had turned off when
#: it was due: nobody sends it any more.
SENT: Final = True

type MarkState = str | Literal[True] | None

#: The ``Order.metadata`` key with the id of the task sending the
#: confirmation email. Apart from ``CONFIRMATION_EMAIL_SENT_AT_KEY``, which
#: is written only once the email went out.
CONFIRMATION_EMAIL_TASK_KEY = "confirmation_email_task"

#: Header of a retry queued by a release whose marks hold a task's id. The
#: release before them marked an email ``SENT`` as it took it, so a retry
#: without the header finds its own mark in that form. It goes with the
#: release after the one that brought it, when no such retry is left.
MARKS_NAME_THEIR_TASK = "order_email_marks_name_their_task"

#: The store's own choice not to send. Any other skip is about the address
#: (none, or suppressed), which staff can correct and ask again.
_TURNED_OFF = frozenset(
    {Status.SKIPPED_FEATURE_OFF, Status.SKIPPED_SWITCHED_OFF}
)


#: The key of ``OrderHistory.new_value`` that names the email a note is
#: about (``EmailMark.name``). Such a note also has ``type`` and ``about``, the
#: email's type and which one of them it is, and ``to``, the address, which
#: erasing the buyer's data looks for (``order.privacy``). One that says how a
#: send ended has ``status`` (a ``Status``, or ``NOT_DUE``) and ``log``, the
#: uuid of its ``EmailLog`` row; one that says that staff asked for the email
#: has ``by`` (``order.communications.send_again``).
NOTE_OF_EMAIL = "order_email"

#: How a send staff asked for ended when the order no longer made the email
#: due by the time its task ran.
NOT_DUE: Final = "not_due"

#: What a note says of an email that did not go out. Staff read it in their
#: own language (``order.admin.order_email_again.history_line``).
_UNSENT: dict[str, str] = {
    Status.FAILED: "could not be sent to",
    Status.SKIPPED_SUPPRESSED: "not sent, the address takes no email:",
    Status.SKIPPED_NO_RECIPIENT: "not sent, the order had no email address",
    NOT_DUE: "not sent, the order no longer called for it:",
}


class EmailMark(ABC):
    """Where one email's mark is kept. Read and written under the lock of
    its order's row, by :class:`EmailClaim`."""

    #: Whether an email the store has turned off is marked ``SENT``, so that
    #: turning it on later sends nothing about the past.
    settles_when_turned_off = True

    #: Whether the release before marks held a task's id marked this email
    #: ``SENT`` as it took it. Goes with ``MARKS_NAME_THEIR_TASK``.
    was_marked_as_taken = True

    def __init__(self, orders: QuerySet[Order], *, name: str) -> None:
        #: The one order the email is about.
        self.orders = orders
        #: Which of the order's emails it is, in the order's history.
        self.name = name

    @abstractmethod
    def read(self, order: Order) -> MarkState: ...

    @abstractmethod
    def write(self, order: Order, state: MarkState) -> None:
        """Keep *state*, and for a task's id the time (:meth:`taken_at`)."""

    @abstractmethod
    def taken_at(self, order: Order) -> datetime:
        """When the task the mark names last began a try, or was queued by
        staff. Only of a mark that holds a task's id."""

    def is_abandoned(self, order: Order, task: Any) -> bool:
        """Whether the mark names a copy of *task* that no longer runs and
        that nothing will run.

        Each try writes the time as it takes the email. It ends within
        ``CELERY_TASK_TIME_LIMIT``, and the next one starts after the task's
        retry delay, so a mark older than both has no try under way. One staff
        queued while the broker was down waits as a ``DeferredDispatch`` for
        as long as that row is kept. A copy that shows up later all the same
        (a queue nobody read for hours) is stopped by the mark
        (:meth:`EmailClaim.take`)."""
        state = self.read(order)
        if state is None or state is SENT:
            return False
        longest = timedelta(
            seconds=settings.CELERY_TASK_TIME_LIMIT + task.default_retry_delay
        )
        return (
            timezone.now() - self.taken_at(order) > longest
            and not DeferredDispatch.objects.filter(
                options__task_id=state
            ).exists()
        )


class OrderMark(EmailMark):
    """A mark in ``Order.metadata``, under *key*, of the order that *lookup*
    finds. The lookup joins no table: the row it finds is locked, and a lock
    is never taken through a join (``shipping.locks``)."""

    def __init__(self, key: str, **lookup: Any) -> None:
        super().__init__(Order.objects.filter(**lookup), name=key)
        self.key = key
        self.time_key = f"{key}_at"

    @override
    def read(self, order: Order) -> MarkState:
        return (order.metadata or {}).get(self.key)

    @override
    def write(self, order: Order, state: MarkState) -> None:
        metadata = dict(order.metadata or {})
        metadata.pop(self.key, None)
        metadata.pop(self.time_key, None)
        if state is not None:
            metadata[self.key] = state
        if isinstance(state, str):
            metadata[self.time_key] = timezone.now().isoformat()
        order.metadata = metadata
        order.save(update_fields=["metadata"])

    @override
    def taken_at(self, order: Order) -> datetime:
        written = (order.metadata or {}).get(self.time_key)
        if written is None:
            # Taken by a release that wrote no time. Taking it saved the
            # order, so it is no newer than the order's last save. Goes with
            # ``MARKS_NAME_THEIR_TASK``.
            return order.updated_at
        return datetime.fromisoformat(written)


class ConfirmationMark(OrderMark):
    """The confirmation's: once it is sent, the time it was
    (``CONFIRMATION_EMAIL_SENT_AT_KEY``). That time stays while it is sent
    again, and is what is left when that send is given back."""

    settles_when_turned_off = False
    was_marked_as_taken = False

    def __init__(self, order_id: int) -> None:
        super().__init__(CONFIRMATION_EMAIL_TASK_KEY, pk=order_id)

    @override
    def read(self, order: Order) -> MarkState:
        if (taken := super().read(order)) is not None:
            return taken
        if (order.metadata or {}).get(CONFIRMATION_EMAIL_SENT_AT_KEY):
            return SENT
        return None

    @override
    def write(self, order: Order, state: MarkState) -> None:
        if state is SENT:
            order.metadata = {
                **(order.metadata or {}),
                CONFIRMATION_EMAIL_SENT_AT_KEY: timezone.now().isoformat(),
            }
            state = None
        super().write(order, state)


class RefundMark(EmailMark):
    """A refund's: its ``RefundNotification`` row, which names no task once
    the email is sent."""

    def __init__(self, refund_id: int) -> None:
        # The money of an order staff deleted is still the customer's.
        super().__init__(
            Order.objects.all_with_deleted().filter(
                pk__in=PaymentTransaction.objects.filter(pk=refund_id).values(
                    "order"
                )
            ),
            name=f"refund_email_{refund_id}",
        )
        self.refund_id = refund_id

    @override
    def read(self, order: Order) -> MarkState:
        row = RefundNotification.objects.filter(
            refund_id=self.refund_id
        ).first()
        if row is None:
            return None
        return row.sending_task or SENT

    @override
    def write(self, order: Order, state: MarkState) -> None:
        if state is None:
            RefundNotification.objects.filter(refund_id=self.refund_id).delete()
            return
        RefundNotification.objects.update_or_create(
            refund_id=self.refund_id,
            # The row of a refund told before is taken again for a new send.
            defaults={
                "sending_task": "" if state is SENT else state,
                "created_at": timezone.now(),
            },
        )

    @override
    def taken_at(self, order: Order) -> datetime:
        return RefundNotification.objects.get(
            refund_id=self.refund_id
        ).created_at


class EmailClaim:
    """One try of *task* to send the email of *mark*, of the type
    *email_type*; *about* names it in the log.

    *again*: staff asked for it, and gave the mark to this task as they did
    (``order.communications.send_again``). It sends only while the mark holds
    its id: a copy whose email was given to a later task, or given back, finds
    nothing to take. *due* says whether the order still makes the email due,
    which can have changed since.

    :meth:`take` it, send, :meth:`settle` it with what the pipeline answered,
    and hand any error to :meth:`failed`.
    """

    def __init__(
        self,
        task: Any,
        mark: EmailMark,
        *,
        email_type: str,
        about: str,
        again: bool,
        due: Callable[[Order], bool],
    ) -> None:
        self.task = task
        self.mark = mark
        self.email_type = email_type
        #: Which one of its type, in the order's history: a refund's amount, a
        #: document's number.
        self.which = ""
        self.again = again
        self.due = due
        self.about = about
        # A task called as a function has no id, and no other copy.
        self.task_id: str = task.request.id or str(uuid.uuid4())
        self.sent = False
        #: What the pipeline answered, once it did (:meth:`settle`).
        self.delivery: email_send.Delivery | None = None

    def take(self) -> bool:
        """Whether this task has the email to send: nobody had it, or an
        earlier try or copy of this task did. Raises ``Order.DoesNotExist``.
        """
        with transaction.atomic():
            order = self._locked().get()
            state = self.mark.read(order)
            nobodys = state is None and not self.again
            if not (nobodys or self._is_own(state)):
                logger.info(
                    "The %s is sent already, or another task is sending it",
                    self.about,
                )
                return False
            if self.again and not self.due(order):
                self.not_due()
                return False
            # On every try: the time of the last one says whether the task is
            # still there (:meth:`EmailMark.is_abandoned`).
            self.mark.write(order, self.task_id)
        return True

    def not_due(self) -> None:
        """The order does not make the email due (any more). Staff who asked
        for it find why it did not go in the order's history."""
        logger.info("The %s is not due", self.about)
        self.give_back(NOT_DUE if self.again else None)

    def settle(self, deliveries: Sequence[email_send.Delivery]) -> bool:
        """Mark the email by what became of it, and say whether the caller
        records the send: not when nothing was sent, nor when another copy of
        this task recorded it. An address that takes no email, or none at all,
        is a line in the order's history."""
        self.delivery = deliveries[0]
        if email_send.was_sent(deliveries):
            self.sent = True
            return self._twice(self._mark_sent)
        status = self.delivery.status
        logger.info("The %s is not sent: %s", self.about, status)
        if status not in _TURNED_OFF:
            self.give_back(status)
        elif self.mark.settles_when_turned_off:
            self._twice(self._mark_sent)
        else:
            self.give_back()
        return False

    def note(self, order: Order, text: str) -> None:
        """Write in the history of *order* that the email went out."""
        delivery = self.delivery
        assert delivery is not None and delivery.recipient is not None
        self._log(
            order, text, to=delivery.recipient.address, status=delivery.status
        )

    def _log(self, order: Order, text: str, *, to: str, status: str) -> None:
        OrderHistory.log_note(
            order=order,
            note=text,
            **{
                NOTE_OF_EMAIL: self.mark.name,
                "type": self.email_type,
                "about": self.which,
                "to": to,
                "status": str(status),
                "log": str(self.delivery.log) if self.delivery else None,
            },
        )

    def give_back(self, unsent: str | None = None) -> None:
        """Nobody has the email any more, if this task had it. *unsent* is
        how the send ended, for the order's history; none when there was
        nothing to send."""
        order = self._twice(self._give_back)
        if order is not None and unsent is not None:
            self._note_unsent(order, unsent)

    def _give_back(self) -> Order | None:
        with transaction.atomic():
            order = self._locked().first()
            if order is None:
                return None
            state = self.mark.read(order)
            if state is None or not self._is_own(state):
                return None
            self.mark.write(order, None)
            return order

    def _note_unsent(self, order: Order, status: str) -> None:
        """Staff learn from the order that its customer was not told. The
        line records a send and never decides one, so one that cannot be
        written is logged, like an ``EmailLog`` row."""
        recipient = self.delivery.recipient if self.delivery else None
        to = recipient.address if recipient is not None else order.email
        try:
            with transaction.atomic():
                self._log(
                    order,
                    f"{self.email_type} {_UNSENT[status]} {to}".rstrip(),
                    to=to,
                    status=status,
                )
        except Error:
            logger.exception(
                "The history does not say that the %s was not sent", self.about
            )

    def failed(self, error: Exception) -> bool:
        """How a try that raised *error* ends: with a retry, or, when none
        follows, with the email given back. Returns what the task returns."""
        if self.sent:
            # The customer has the message. What failed after it (the mark,
            # the history note) must not send them a second one.
            logger.error(
                "The %s was sent, but the bookkeeping after it failed: %s",
                self.about,
                error,
            )
            return True
        if self.task.request.retries < self.task.max_retries:
            self.retry(exc=error)
        self.give_back(Status.FAILED)
        return False

    def retry(self, **options: Any) -> NoReturn:
        """Try again later and keep the email until then. When no retry is
        coming (the error is final, ``MonitoredTask.retry``; the broker did
        not take the message; the task was called as a function) it is given
        back."""
        try:
            raise self.task.retry(
                headers={MARKS_NAME_THEIR_TASK: True}, **options
            )
        except Retry:
            raise
        except BaseException:
            self.give_back(Status.FAILED)
            raise

    def _is_own(self, state: MarkState) -> bool:
        if state is SENT:
            return (
                self.mark.was_marked_as_taken
                and self.task.request.retries > 0
                and MARKS_NAME_THEIR_TASK
                not in (self.task.request.headers or {})
            )
        return state == self.task_id

    def _twice[T](self, write: Callable[[], T]) -> T:
        """*write*, tried once more when the database fails it (the wait for
        the order's lock ran out, the connection broke). A mark left with
        this task's id would keep the email from every later task."""
        try:
            return write()
        except TRANSIENT_DB_ERRORS as error:
            logger.warning(
                "The mark of the %s is not written (%s): once more",
                self.about,
                type(error).__name__,
            )
            return write()

    def _mark_sent(self) -> bool:
        with transaction.atomic():
            order = self._locked().first()
            if order is None or self.mark.read(order) is SENT:
                return False
            self.mark.write(order, SENT)
        return True

    def _locked(self) -> QuerySet[Order]:
        return self.mark.orders.select_for_update()
