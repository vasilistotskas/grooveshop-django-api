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
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from core.retry import TRANSIENT_DB_ERRORS
from core.utils.redaction import REDACTED
from emails import send as email_send
from emails.optout import address_hash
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

#: The store's own choice not to send. Any other skip is about the address
#: (none, or suppressed), which staff can correct and ask again.
_TURNED_OFF = frozenset(
    {Status.SKIPPED_FEATURE_OFF, Status.SKIPPED_SWITCHED_OFF}
)


#: The key of ``OrderHistory.new_value`` that names the email a note is
#: about (``EmailMark.name``). Such a note also has ``type`` and ``about``, the
#: email's type and which one of them it is, and ``to``, the address, which
#: erasing the buyer's data looks for (``order.privacy``). One that says how a
#: send ended has ``status`` (a ``Status``, ``NOT_DUE`` or
#: ``ADDRESS_CHANGED``) and ``log``, the uuid of its ``EmailLog`` row; one that says that staff asked for the email
#: has ``by`` (``order.communications.send_again``).
NOTE_OF_EMAIL = "order_email"

#: How a send staff asked for ended when the order no longer made the email
#: due by the time its task ran.
NOT_DUE: Final = "not_due"

#: How it ended when the order's address was no longer the one staff saw and
#: asked for.
ADDRESS_CHANGED: Final = "address_changed"

#: What a note says of an email that did not go out. Staff read it in their
#: own language (``order.admin.order_email_again.history_line``).
_UNSENT: dict[str, str] = {
    Status.FAILED: "could not be sent to",
    Status.SKIPPED_SUPPRESSED: "not sent, the address takes no email:",
    Status.SKIPPED_NO_RECIPIENT: "not sent, the order had no email address",
    Status.SKIPPED_FEATURE_OFF: "not sent, the store had it turned off:",
    Status.SKIPPED_SWITCHED_OFF: "not sent, the store had it turned off:",
    NOT_DUE: "not sent, the order no longer called for it:",
    ADDRESS_CHANGED: "not sent, the order's address had changed, now",
}


class EmailMark(ABC):
    """Where one email's mark is kept. Read and written under the lock of
    its order's row, by :class:`EmailClaim`."""

    #: Whether an email the store has turned off is marked ``SENT``, so that
    #: turning it on later sends nothing about the past.
    settles_when_turned_off = True

    def __init__(self, orders: QuerySet[Order], *, name: str) -> None:
        #: The one order the email is about.
        self.orders = orders
        #: Which of the order's emails it is, in the order's history.
        self.name = name
        #: The ``Order.metadata`` key that says the email was settled once
        #: (``SENT``) before staff asked for it again.
        self.sent_before_key = f"{name}_sent_before"

    def was_sent_before(self, order: Order) -> bool:
        """Whether the email was ``SENT`` before the task that has it now."""
        return bool((order.metadata or {}).get(self.sent_before_key))

    def round(self, order: Order) -> int:
        """How many times the email started over, about another document
        (:meth:`OrderMark.start_over`)."""
        return 0

    def hand_to(self, order: Order, task_id: str) -> None:
        """Give the email to the task staff queue for it, and keep whether it
        was sent already."""
        if self.read(order) is SENT and not self.was_sent_before(order):
            order.metadata = {
                **(order.metadata or {}),
                self.sent_before_key: True,
            }
            order.save(update_fields=["metadata"])
        self.write(order, task_id)

    def take_back(self, order: Order) -> None:
        """The task that had the email did not send it: the mark is what it was
        before staff asked, so no event sends a second one by itself."""
        self.write(order, SENT if self.was_sent_before(order) else None)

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
        retry delay, so a mark older than both has no try under way. One that
        cannot open its store meanwhile (the database is away, ``TenantTask``)
        comes later than that, up to an hour. One staff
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
        self.round_key = f"{key}_round"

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
        return datetime.fromisoformat((order.metadata or {})[self.time_key])

    @override
    def round(self, order: Order) -> int:
        return (order.metadata or {}).get(self.round_key, 0)

    def start_over(self, order: Order) -> None:
        """The email is about another document from now on, which nobody was
        sent. A task still sending the one before it no longer has the mark
        (:meth:`EmailClaim.settle`). *order* is locked by the caller."""
        metadata = dict(order.metadata or {})
        metadata.pop(self.sent_before_key, None)
        metadata[self.round_key] = self.round(order) + 1
        order.metadata = metadata
        self.write(order, None)


class ConfirmationMark(OrderMark):
    """The confirmation's: once it is sent, the time it was
    (``CONFIRMATION_EMAIL_SENT_AT_KEY``). That time stays while it is sent
    again, and is what is left when that send is given back."""

    settles_when_turned_off = False

    def __init__(self, order_id: int) -> None:
        super().__init__(CONFIRMATION_EMAIL_TASK_KEY, pk=order_id)
        self.sent_before_key = CONFIRMATION_EMAIL_SENT_AT_KEY

    @override
    def read(self, order: Order) -> MarkState:
        if (taken := super().read(order)) is not None:
            return taken
        if (order.metadata or {}).get(CONFIRMATION_EMAIL_SENT_AT_KEY):
            return SENT
        return None

    @override
    def take_back(self, order: Order) -> None:
        self.write(order, None)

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
        super().__init__(
            Order.objects.filter(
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

    *asked_for*: staff asked for it, and gave the mark to this task as they did
    (``order.communications.send_again``); the keyed hash of the address they
    saw, since a message names no address. It sends only while the mark holds
    its id: a copy whose email was given to a later task, or given back, finds
    nothing to take. It sends to that address alone, and only while the order
    still makes the email due (*due*).

    :meth:`take` it, send it from the order that gives, :meth:`settle` it with
    what the pipeline answered, and hand any error to :meth:`failed`.

    How the send ended is a line in the order's history, written with the mark
    under the order's lock. So the lines are in the order of the sends, and none
    names an address the customer had erased meanwhile.
    """

    def __init__(
        self,
        task: Any,
        mark: EmailMark,
        *,
        email_type: str,
        about: str,
        asked_for: str,
        due: Callable[[Order], bool],
    ) -> None:
        self.task = task
        self.mark = mark
        self.email_type = email_type
        #: Which one of its type, in the order's history: a refund's amount, a
        #: document's number.
        self.which = ""
        self.asked_for = asked_for
        self.again = bool(asked_for)
        self.due = due
        self.about = about
        # A task called as a function has no id, and no other copy.
        self.task_id: str = task.request.id or str(uuid.uuid4())
        self.sent = False
        #: The round of the mark this try took (:meth:`EmailMark.round`).
        self.round = 0
        #: What the pipeline answered, once it did (:meth:`settle`).
        self.delivery: email_send.Delivery | None = None
        #: The order's address as this try took the email.
        self.address: str | None = None

    def take(self) -> Order | None:
        """The order to send the email from, when this task has it to send:
        nobody had it, or an earlier try or copy of this task did. It is the
        order as it was judged, under its lock: one read before could name an
        address corrected since. Raises ``Order.DoesNotExist``."""
        with transaction.atomic():
            order = self._locked().get()
            state = self.mark.read(order)
            nobodys = state is None and not self.again
            if not (nobodys or state == self.task_id):
                logger.info(
                    "The %s is sent already, or another task is sending it",
                    self.about,
                )
                return None
            if self.again and (
                order.personal_data_erased_at is not None or not self.due(order)
            ):
                self.not_due()
                return None
            if self.again and address_hash(order.email or "") != self.asked_for:
                logger.info("The %s was asked for another address", self.about)
                self.give_back(ADDRESS_CHANGED)
                return None
            # On every try: the time of the last one says whether the task is
            # still there (:meth:`EmailMark.is_abandoned`).
            self.mark.write(order, self.task_id)
            self.round = self.mark.round(order)
            self.address = order.email
        return order

    def not_due(self) -> None:
        """The order does not make the email due (any more). Staff who asked
        for it find why it did not go in the order's history."""
        logger.info("The %s is not due", self.about)
        self.give_back(NOT_DUE if self.again else None)

    def settle(
        self,
        deliveries: Sequence[email_send.Delivery],
        said: Callable[[str], str],
    ) -> bool:
        """Mark the email by what became of it, with its line in the order's
        history: *said* words it for one that went out, given its address. Says
        whether this copy of the task recorded a send, so what else the caller
        records of it is recorded once."""
        self.delivery = deliveries[0]
        if email_send.was_sent(deliveries):
            self.sent = True
            return self._twice(lambda: self._mark_sent(said))
        status = self.delivery.status
        logger.info("The %s is not sent: %s", self.about, status)
        if status not in _TURNED_OFF:
            self.give_back(status)
            return False
        # The store's choice, and no news to it, except to whoever asked.
        unsent = status if self.again else None
        if self.mark.settles_when_turned_off:
            self._twice(lambda: self._mark_turned_off(unsent))
        else:
            self.give_back(unsent)
        return False

    def give_back(self, unsent: str | None = None) -> None:
        """This task has the email no more, if it had it
        (:meth:`EmailMark.take_back`). *unsent* is how the send ended, for the
        order's history; none when there was nothing to send."""
        self._twice(lambda: self._give_back(unsent))

    def _give_back(self, unsent: str | None) -> None:
        with transaction.atomic():
            order = self._locked().first()
            if order is None:
                return
            if self.mark.read(order) == self.task_id:
                self.mark.take_back(order)
                self._log_unsent(order, unsent)

    def _log_unsent(self, order: Order, unsent: str | None) -> None:
        """Staff learn from the order that its customer was not told."""
        if unsent is not None:
            self._log(
                order,
                lambda to: f"{self.email_type} {_UNSENT[unsent]} {to}".rstrip(),
                status=unsent,
            )

    def _log(
        self, order: Order, said: Callable[[str], str], *, status: str
    ) -> None:
        """Add the line to the history of *order*, which is locked. It records
        a send and never decides one: one that cannot be written is logged, like
        an ``EmailLog`` row, and the mark stands. When the connection broke the
        mark goes with the line, so that is raised, for the second try
        (:meth:`_twice`)."""
        recipient = self.delivery.recipient if self.delivery else None
        if order.personal_data_erased_at is not None:
            to = REDACTED
        elif status == ADDRESS_CHANGED:
            to = order.email
        elif recipient is not None:
            to = recipient.address
        else:
            to = order.email if self.address is None else self.address
        try:
            with transaction.atomic():
                OrderHistory.log_note(
                    order=order,
                    note=said(to),
                    **{
                        NOTE_OF_EMAIL: self.mark.name,
                        "type": self.email_type,
                        "about": self.which,
                        "to": to,
                        "status": str(status),
                        "log": str(self.delivery.log)
                        if self.delivery
                        else None,
                    },
                )
        except Exception:
            if transaction.get_rollback():
                raise
            logger.exception(
                "The order's history has no line of the %s", self.about
            )

    def failed(self, error: Exception) -> bool:
        """How a try that raised *error* ends: with a retry, or, when none
        follows, with the email given back. Returns what the task returns."""
        if self.sent:
            # The customer has the message. What failed after it must not send
            # them a second one.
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
            raise self.task.retry(**options)
        except Retry:
            raise
        except BaseException:
            self.give_back(Status.FAILED)
            raise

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

    def _mark_sent(self, said: Callable[[str], str]) -> bool:
        with transaction.atomic():
            order = self._locked().first()
            if order is None:
                return False
            # Of a mark that started over only the history is this task's: it
            # told of the document before.
            if self.mark.round(order) == self.round:
                if self.mark.read(order) is SENT:
                    return False
                self.mark.write(order, SENT)
            self._log(order, said, status=Status.SENT)
        return True

    def _mark_turned_off(self, unsent: str | None) -> None:
        with transaction.atomic():
            order = self._locked().first()
            if (
                order is not None
                and self.mark.round(order) == self.round
                and self.mark.read(order) is not SENT
            ):
                self.mark.write(order, SENT)
                self._log_unsent(order, unsent)

    def _locked(self) -> QuerySet[Order]:
        return self.mark.orders.select_for_update()
