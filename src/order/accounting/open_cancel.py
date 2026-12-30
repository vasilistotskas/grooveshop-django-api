"""May a myDATA document be acted on now? Not while a cancel of it is open: it
is to be canceled at AADE, or a cancel was sent and what became of it is not
known (``MyDataRegistration.has_open_cancel``).

Every place that credits a document, sends or closes one that names it, hands
it to the customer, counts what it is for or replaces it asks this one question
first. The places, and what waits in each, are the table of
``docs/order/fiscal-mydata.md`` ("Who asks before acting"), and
``tests/integration/order/test_open_cancel_places.py`` holds the code to it.

An act that writes asks under the order's row, and the time of a cancel is
written under the same row before it is sent (``persist_cancel_intent``): either
the act committed first, or it finds the cancel. When the answer comes, what
waited goes on by itself (``order.tasks.credit_receipts.go_on_with``). A cancel
nobody can learn the end of is left to staff, once (:func:`hold_for_staff`).

The other way round, a receipt is not canceled while a credit or a return
receipt of it is in force (:func:`in_force_of`). That too is judged under the
order's row, in the step that writes the cancel, and the send of such a document
is written under the same row (``persist_submission_intent``): of the two, only
one reaches AADE.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _

from order.accounting.movement import sends_without_an_answer
from order.accounting.mydata import config as mydata_config
from order.models.history import OrderHistory
from order.models.invoice import Invoice, MyDataStatus, held_by_aade_q
from order.models.retail_credit import RetailCredit
from order.models.return_receipt import ReturnReceipt

logger = logging.getLogger(__name__)

#: Why AADE cannot say what stands of a document, for the note staff get.
NOT_LISTED = "myDATA does not list it for the store's current credentials"
CREDENTIALS_REFUSED = "myDATA refuses the store's current credentials"


def why_wait(*documents: Any) -> str | None:
    """Why *documents* may not be acted on now, for staff to read, or ``None``
    when they may. Each is read again here, never judged by what the caller
    loaded before its lock."""
    undecided = []
    for document in documents:
        now = type(document)._default_manager.get(pk=document.pk)
        if not now.has_open_cancel():
            continue
        if now.mydata_cancel_unanswered_at is None:
            return _(
                "Receipt %(number)s waits to be canceled in myDATA. The "
                "order's history says what it waits for: try again after it."
            ) % {"number": now.document_number}
        undecided.append(now)
    if not undecided:
        return None
    return _(
        "It is not known whether myDATA canceled %(documents)s, so nothing "
        "else is done with it. %(asks)s"
    ) % {
        "documents": ", ".join(each.document_number for each in undecided),
        "asks": _(
            "The platform cannot find out by itself: the order's history "
            "says what to do."
        )
        if any(each.cancel_held_for_staff_at for each in undecided)
        else who_asks(),
    }


def documents_in_force() -> list[QuerySet[Any]]:
    """The credits and the return receipts that AADE holds or may hold, and
    that are not canceled: :func:`in_force_of` for every receipt at once."""
    return [
        kind._default_manager.filter(held_by_aade_q()).exclude(
            mydata_status=MyDataStatus.CANCELED
        )
        for kind in (RetailCredit, ReturnReceipt)
    ]


def in_force_of(receipt: Invoice) -> list[RetailCredit | ReturnReceipt]:
    """The documents that keep *receipt* from being canceled in myDATA, and a
    canceled one from being replaced: each names it, and AADE holds it or may.
    One that AADE never had does not: it is withdrawn with the receipt
    (``order.tasks.credit_receipts.go_on_with``)."""
    return [
        document
        for documents in documents_in_force()
        for document in documents.filter(invoice=receipt).order_by("pk")
    ]


def what_to_cancel_first(
    documents: Sequence[RetailCredit | ReturnReceipt],
) -> str:
    """Which of the *documents* in force of a receipt (:func:`in_force_of`)
    staff cancel before they do anything with the receipt, and when they may
    not. One that AADE has not answered for cannot be canceled yet."""
    unknown = [each for each in documents if each.mydata_mark is None]
    if unknown:
        asked_again = all(
            sends_without_an_answer(
                type(each)._default_manager.filter(pk=each.pk)
            ).exists()
            or each.mydata_status == MyDataStatus.SUBMITTED
            for each in unknown
        )
        return _(
            "It is not known whether myDATA holds %(documents)s, issued for "
            "the receipt. %(asks)s"
        ) % {
            "documents": _named(unknown),
            "asks": who_asks()
            if asked_again
            else _(
                "The platform cannot find out by itself: the order's history "
                "says what to do."
            ),
        }
    first = _(
        "In force in myDATA for the receipt: %(documents)s. Cancel that there "
        "first, from its own page."
    ) % {"documents": _named(documents)}
    if not any(isinstance(each, RetailCredit) for each in documents):
        return first
    return " ".join(
        (
            first,
            _(
                "Only what the customer was never given may be canceled. If "
                "they were given the receipt or the credit, cancel neither: "
                "the credit already corrects the receipt."
            ),
        )
    )


def _named(documents: Sequence[RetailCredit | ReturnReceipt]) -> str:
    return ", ".join(
        (
            _("credit document %(number)s")
            if isinstance(each, RetailCredit)
            else _("return receipt %(number)s")
        )
        % {"number": each.document_number}
        for each in documents
    )


def who_asks() -> str:
    """What becomes of a question to AADE that has no answer."""
    if mydata_config.load_config().is_ready():
        return _("The platform asks again by itself: try again in a while.")
    return _(
        "The platform can ask only while myDATA is on in the store settings: "
        "switch it on, and try again once this order's history has the answer."
    )


def ask_later_or_hold(document: Any, why: str) -> str:
    """AADE cannot say what stands of *document*, and asking again may not
    change it (*why*). The sweep asks for ``MYDATA_CANCEL_ASK_HOURS`` from the
    first question that failed (``cancel_asks_failed_since``), in silence;
    then it is left to staff."""
    now = timezone.now()
    since = document.cancel_asks_failed_since or now
    if now - since <= timedelta(hours=settings.MYDATA_CANCEL_ASK_HOURS):
        document.cancel_asks_failed_since = since
        # ``updated_at``: to the back of the sweep.
        document.save(update_fields=["cancel_asks_failed_since", "updated_at"])
        return "not_known"
    return hold_for_staff(document, why)


def hold_for_staff(document: Any, why: str) -> str:
    """Stop asking about *document*: one note and one line in the log. Staff
    press the cancel again once myDATA shows it to the store, or say that it
    stands (:func:`staff_say_it_stands`)."""
    now = timezone.now()
    type(document)._default_manager.filter(pk=document.pk).update(
        cancel_held_for_staff_at=now,
        cancel_asks_failed_since=None,
        updated_at=now,
    )
    number = document.document_number
    logger.error(
        "Whether myDATA canceled %s (order #%s) is left to staff: %s",
        number,
        document.order_id,
        why,
    )
    cancel = (
        '"Cancel receipt in myDATA (issued in error)" on the order'
        if isinstance(document, Invoice)
        else '"Cancel in myDATA (issued in error)" on its page'
    )
    stands = (
        "Record returned parcel (myDATA)"
        if isinstance(document, ReturnReceipt)
        else "Issue credit documents (myDATA)"
    )
    OrderHistory.log_note(
        order=document.order,
        note=(
            f"It is not known whether {number} is canceled in myDATA: a "
            f"cancellation of it was asked for, and {why}. The platform does "
            "not ask again by itself. Check with your accountant what stands. "
            f"If it is canceled, or has to be, press {cancel} once myDATA "
            f'shows it to the store again. If it stands, press "{stands}" on '
            "the order: what waited for it goes on."
        ),
    )
    return "held_for_staff"


def held_without_a_mark(document: Any, aade_said: str) -> str:
    """AADE answers that it holds *document* already (228), and does not list
    it, so the platform cannot record its MARK: what staff do about it. AADE's
    words are quoted, and may name the MARK. The platform does not
    ask again by itself. The button they press does: AADE registers nothing
    twice under one uid, and the MARK is looked for again."""
    if isinstance(document, Invoice):
        button = _("Send receipt to myDATA")
    elif isinstance(document, RetailCredit):
        button = _("Issue credit documents (myDATA)")
    else:
        button = _("Record returned parcel (myDATA)")
    return _(
        "myDATA answered that it holds %(number)s already (“%(said)s”), and "
        "does not show it to the store, so the platform could not record its "
        "MARK. Look for it in myDATA with your accountant: by the MARK, if "
        "the answer names one, or by series %(series)s, number %(aa)s. Once "
        "it is there, press “%(button)s” on the order, and the platform finds "
        "it. If it is not there, check the store's myDATA user ID and "
        "subscription key, and ask AADE about the uid %(uid)s. Until the "
        "platform has its MARK, neither it nor its receipt can be canceled."
    ) % {
        "number": document.document_number,
        "said": aade_said,
        "series": document.mydata_series,
        "aa": document.mydata_aa,
        "button": button,
        "uid": document.mydata_uid,
    }


def staff_say_it_stands(document: Any) -> bool:
    """Staff act on *document*, which was left to them (:func:`hold_for_staff`):
    it stands, and no cancel of it is open. Nothing of any other. The caller
    holds the order's row."""
    return bool(
        type(document)
        ._default_manager.filter(
            pk=document.pk, cancel_held_for_staff_at__isnull=False
        )
        .update(
            mydata_cancel_unanswered_at=None,
            cancel_held_for_staff_at=None,
            updated_at=timezone.now(),
        )
    )
