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
from typing import Any, Final, Literal, NoReturn, override

from celery.exceptions import Retry
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from core.retry import TRANSIENT_DB_ERRORS
from emails import send as email_send
from emails.status import Status
from order.lifecycle.confirmation import CONFIRMATION_EMAIL_SENT_AT_KEY
from order.models import Order, PaymentTransaction, RefundNotification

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


class EmailMark(ABC):
    """Where one email's mark is kept. Read and written under the lock of
    its order's row, by :class:`EmailClaim`."""

    #: Whether an email the store has turned off is marked ``SENT``, so that
    #: turning it on later sends nothing about the past.
    settles_when_turned_off = True

    #: Whether the release before marks held a task's id marked this email
    #: ``SENT`` as it took it. Goes with ``MARKS_NAME_THEIR_TASK``.
    was_marked_as_taken = True

    def __init__(self, orders: QuerySet[Order]) -> None:
        #: The one order the email is about.
        self.orders = orders

    @abstractmethod
    def read(self, order: Order) -> MarkState: ...

    @abstractmethod
    def write(self, order: Order, state: MarkState) -> None: ...


class OrderMark(EmailMark):
    """A mark in ``Order.metadata``, under *key*, of the order that *lookup*
    finds. The lookup joins no table: the row it finds is locked, and a lock
    is never taken through a join (``shipping.locks``)."""

    def __init__(self, key: str, **lookup: Any) -> None:
        super().__init__(Order.objects.filter(**lookup))
        self.key = key

    @override
    def read(self, order: Order) -> MarkState:
        return (order.metadata or {}).get(self.key)

    @override
    def write(self, order: Order, state: MarkState) -> None:
        metadata = dict(order.metadata or {})
        metadata.pop(self.key, None)
        if state is not None:
            metadata[self.key] = state
        order.metadata = metadata
        order.save(update_fields=["metadata"])


class ConfirmationMark(OrderMark):
    """The confirmation's: once it is sent, the time it was
    (``CONFIRMATION_EMAIL_SENT_AT_KEY``)."""

    settles_when_turned_off = False
    was_marked_as_taken = False

    def __init__(self, order_id: int) -> None:
        super().__init__(CONFIRMATION_EMAIL_TASK_KEY, pk=order_id)

    @override
    def read(self, order: Order) -> MarkState:
        if (order.metadata or {}).get(CONFIRMATION_EMAIL_SENT_AT_KEY):
            return SENT
        return super().read(order)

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
            )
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
            defaults={"sending_task": "" if state is SENT else state},
        )


class EmailClaim:
    """One try of *task* to send the email of *mark*; *about* names it in
    the log.

    :meth:`take` it, send, :meth:`settle` it with what the pipeline answered,
    and hand any error to :meth:`failed`.
    """

    def __init__(self, task: Any, mark: EmailMark, *, about: str) -> None:
        self.task = task
        self.mark = mark
        self.about = about
        # A task called as a function has no id, and no other copy.
        self.task_id: str = task.request.id or str(uuid.uuid4())
        self.sent = False

    def take(self) -> bool:
        """Whether this task has the email to send: nobody had it, or an
        earlier try or copy of this task did. Raises ``Order.DoesNotExist``.
        """
        with transaction.atomic():
            order = self._locked().get()
            state = self.mark.read(order)
            if state is not None and not self._is_own(state):
                logger.info(
                    "The %s is sent already, or another task is sending it",
                    self.about,
                )
                return False
            if state != self.task_id:
                self.mark.write(order, self.task_id)
        return True

    def settle(self, deliveries: Sequence[email_send.Delivery]) -> bool:
        """Mark the email by what became of it, and say whether the caller
        records the send: not when nothing was sent, nor when another copy of
        this task recorded it."""
        if email_send.was_sent(deliveries):
            self.sent = True
            return self._twice(self._mark_sent)
        status = deliveries[0].status
        logger.info("The %s is not sent: %s", self.about, status)
        if status in _TURNED_OFF and self.mark.settles_when_turned_off:
            self._twice(self._mark_sent)
        else:
            self.give_back()
        return False

    def give_back(self) -> None:
        """Nobody has the email any more, if this task had it."""
        self._twice(self._give_back)

    def _give_back(self) -> None:
        with transaction.atomic():
            order = self._locked().first()
            if order is None:
                return
            state = self.mark.read(order)
            if state is not None and self._is_own(state):
                self.mark.write(order, None)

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
        self.give_back()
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
            self.give_back()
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
