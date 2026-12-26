"""Staff send one of an order's emails again, to the order's address as it is
now (``docs/order/email-again.md``).

:func:`emails_due` lists the emails the order as it is now makes due, with how
the last send of each ended. :func:`send_again` takes the claim of one
(``order.communications.email_claim``) for a new task, under the order's lock:
that claim is the only gate, here as for every other sender.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from emails import send as email_send
from emails import suppression
from emails.models import EmailLog
from emails.optout import address_hash
from emails.registry import registry, type_title
from order.communications.due import (
    confirmation_due,
    refund_stands,
    registered_credits,
    told_status,
)
from order.communications.email_claim import (
    NOTE_OF_EMAIL,
    SENT,
    ConfirmationMark,
    EmailMark,
    MarkState,
    OrderMark,
    RefundMark,
)
from order.emails.context import STATUS_EMAIL_KEYS, confirmation_type
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import Order, OrderHistory
from order.models.order import status_update_reservation_key
from order.tasks.credit_receipts import credit_email_mark, send_credit_email
from order.tasks.email import (
    send_order_confirmation_email,
    send_order_status_update_email,
    send_refund_confirmation_email,
)
from order.tasks.receipts import INVOICE_EMAIL_SENT_FLAG, send_invoice_email
from order.tasks.shipping_email import (
    SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG,
    send_shipping_notification_email,
    shipping_email_due,
)
from tenant import celery as tenant_celery


class NotSentAgain(Exception):
    """The email is not sent again; the message tells staff why."""


@dataclass(frozen=True, slots=True)
class Attempt:
    """How the last send of an email ended: a ``Status``, ``NOT_DUE`` or
    ``ADDRESS_CHANGED``."""

    status: str
    at: datetime
    to: str


@dataclass(frozen=True, slots=True)
class DueEmail:
    """An email the order makes due, and what is known of it."""

    type_key: str
    #: Which one, where an order can have several: a refund's amount, a
    #: document's number.
    about: str
    mark: EmailMark
    task: Any
    args: tuple[Any, ...]
    state: MarkState = None
    last: Attempt | None = None
    #: The id of the newest line about it in the order's history.
    line: int = 0
    #: The task that had it is gone, and nothing will send it
    #: (``EmailMark.is_abandoned``).
    abandoned: bool = False

    @property
    def title(self) -> str:
        return email_title(self.type_key, self.about)

    @property
    def being_sent(self) -> bool:
        return (
            self.state is not None
            and self.state is not SENT
            and not self.abandoned
        )


def email_title(type_key: str, about: str) -> str:
    title = type_title(type_key)
    return f"{title}: {about}" if about else title


def _due(order: Order) -> Iterator[DueEmail]:
    if confirmation_due(order):
        yield DueEmail(
            confirmation_type(order),
            "",
            ConfirmationMark(order.pk),
            send_order_confirmation_email,
            (order.pk,),
        )
    if shipping_email_due(order):
        yield DueEmail(
            "order.shipped",
            "",
            OrderMark(SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG, pk=order.pk),
            send_shipping_notification_email,
            (order.pk,),
        )
    status = told_status(order)
    if status is not None:
        yield DueEmail(
            STATUS_EMAIL_KEYS[status],
            "",
            OrderMark(
                status_update_reservation_key(order.pk, status), pk=order.pk
            ),
            send_order_status_update_email,
            (order.pk, str(status)),
        )
    invoice = getattr(order, "invoice", None)
    if invoice is not None and invoice.is_deliverable():
        yield DueEmail(
            "order.receipt_issued",
            invoice.invoice_number,
            OrderMark(INVOICE_EMAIL_SENT_FLAG, pk=order.pk),
            send_invoice_email,
            (order.pk,),
        )
    for refund in order.payment_transactions.filter(
        kind=PaymentTransactionKind.REFUND
    ).order_by("pk"):
        if not refund_stands(refund):
            continue
        yield DueEmail(
            "order.refunded",
            str(refund.amount),
            RefundMark(refund.pk),
            send_refund_confirmation_email,
            (refund.pk,),
        )
    for credit in registered_credits().filter(order=order).order_by("pk"):
        yield DueEmail(
            "order.credit_issued",
            credit.credit_number,
            credit_email_mark(credit.pk),
            send_credit_email,
            (credit.pk,),
        )


def _history(order: Order) -> tuple[dict[str, int], dict[str, Attempt]]:
    """The newest line of the order's history about each of its emails, and
    how the last send of each ended. What the provider reported since is on
    the send's ``EmailLog`` row; once that is purged, the line's word stands."""
    lines: dict[str, int] = {}
    ended: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for pk, at, value in (
        OrderHistory.objects.for_order(order)
        .filter(new_value__has_key=NOTE_OF_EMAIL)
        .order_by("pk")
        .values_list("pk", "created_at", "new_value")
    ):
        name = value[NOTE_OF_EMAIL]
        lines[name] = pk
        if "status" in value:
            ended[name] = (at, value)
    reported = {
        str(row): status
        for row, status in EmailLog.objects.filter(
            uuid__in=[
                value["log"] for _at, value in ended.values() if value["log"]
            ]
        ).values_list("uuid", "status")
    }
    return lines, {
        name: Attempt(
            reported.get(value["log"], value["status"]),
            at,
            value["to"],
        )
        for name, (at, value) in ended.items()
    }


def emails_due(order: Order) -> list[DueEmail]:
    """The emails *order* makes due as it is now, that its store sends."""
    due = [each for each in _due(order) if email_send.is_type_on(each.type_key)]
    lines, ended = _history(order)
    return [
        DueEmail(
            each.type_key,
            each.about,
            each.mark,
            each.task,
            each.args,
            state=each.mark.read(order),
            last=ended.get(each.mark.name),
            line=lines.get(each.mark.name, 0),
            abandoned=each.mark.is_abandoned(order, each.task),
        )
        for each in due
    ]


def why_none(order: Order, due: list[DueEmail]) -> StrOrPromise | None:
    """Why no email of *order* can be sent now, and what to do about it, or
    ``None`` when one can."""
    if order.personal_data_erased_at is not None:
        return _(
            "The customer's personal data has been erased from this order, so "
            "there is nobody to write to."
        )
    if not due:
        return _(
            "This order has no email to send again as it is now. An order "
            "whose online payment has not arrived has not been announced to "
            "its customer, and an email your store turned off is not sent."
        )
    if not order.email:
        return _(
            "This order has no email address. Write it under “Customer "
            "Information”, save the order and try again."
        )
    # None of them is marketing, so what blocks one blocks them all.
    if suppression.blocking(order.email, registry.get(due[0].type_key)):
        return _(
            "The address %(address)s does not take email: an earlier message "
            "to it came back, so nothing more is sent there. If it is wrong, "
            "correct it under “Customer Information”, save the order and try "
            "again. If it is right, the store's owner or an administrator "
            "takes it off the “Suppression list”, on the page “Emails”, and "
            "the email can be sent again. If it is refused once more, the "
            "email provider blocks it too: ask the platform's support."
        ) % {"address": order.email}
    return None


def choice_of(order: Order, each: DueEmail) -> str:
    """*each* as staff are shown it: an answer is for this email, to this
    address, with nothing sent since."""
    return f"{each.mark.name}:{each.line}:{order.email}"


def send_again(
    order_id: int, choice: str, *, by: str
) -> tuple[Order, DueEmail]:
    """Queue the email *choice* (:func:`choice_of`) names, asked for by the
    staff member *by*, or raise :class:`NotSentAgain` and change nothing.

    The mark is given to the new task here, under the order's lock and in the
    transaction that queues it. A second press finds it taken, or finds the
    line this one wrote; the task's retries and the copies of its message
    carry its id, so they go on under the same claim. An abandoned mark is
    taken over: a late copy of the task it named no longer finds its id there.
    The task is told the address as its keyed hash, and sends to no other
    (``EmailClaim.take``).
    """
    with transaction.atomic():
        # The order alone: a lock is never taken through a join
        # (``shipping.locks``).
        order = Order.objects.select_for_update().get(pk=order_id)
        due = emails_due(order)
        refusal = why_none(order, due)
        if refusal is not None:
            raise NotSentAgain(refusal)
        chosen = next(
            (each for each in due if choice_of(order, each) == choice), None
        )
        if chosen is None:
            raise NotSentAgain(
                _(
                    "Nothing was sent: the order, its address or its emails "
                    "changed since you opened the list. Open it again."
                )
            )
        if chosen.being_sent:
            raise NotSentAgain(
                _("Nothing was sent: this email is already on its way out.")
            )
        task_id = str(uuid.uuid4())
        chosen.mark.hand_to(order, task_id)
        OrderHistory.log_note(
            order=order,
            note=f"{by} asked for {chosen.type_key} to be sent again to "
            f"{order.email}",
            **{
                NOTE_OF_EMAIL: chosen.mark.name,
                "type": chosen.type_key,
                "about": chosen.about,
                "to": order.email,
                "by": by,
            },
        )
        tenant_celery.dispatch_on_commit(
            chosen.task,
            chosen.args,
            {"asked_for": address_hash(order.email)},
            task_id=task_id,
        )
    return order, chosen
