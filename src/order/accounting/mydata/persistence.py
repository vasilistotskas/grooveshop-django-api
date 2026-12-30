"""What AADE's answers, and our own refusals, write on a document's row:
the claim of a send (``SendClaim``), its registration, its refusal or
silence, and its cancellation. Every write re-reads the row under its lock.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from enum import Enum
from typing import Any

from django.db import transaction
from django.utils import timezone

from order.accounting.movement import (
    ReceiptMovement,
    send_in_flight,
    stamp_if_left_unregistered,
)
from order.accounting.mydata.config import MyDataConfig
from order.accounting.mydata.exceptions import (
    MyDataDocumentInForce,
    MyDataSendInFlight,
)
from order.accounting.mydata.parser import ResponseRow, TransmittedDoc
from order.accounting.mydata.types import (
    ERROR_DUPLICATE_UID,
    ERROR_NO_ANSWER,
    MarkLookup,
)
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.models.retail_credit import RetailCredit
from order.models.return_receipt import ReturnReceipt
lazy from order.accounting import open_cancel


def persist_send_error(invoice: Any, *, code: str, message: str) -> None:
    """Record why the send just made has no registration, the status left
    SUBMITTED: ``ERROR_NO_ANSWER`` when AADE did not answer (or not
    readably), so it may be registered, the next send first looks its MARK
    up, and ``order.tasks.retry_receipts_with_mydata`` sends a receipt with
    movement again until it is; AADE's own code when it refused the
    credentials. A row registered meanwhile by another sender is left as
    it is.

    The answer belongs to the send *invoice* made (``mydata_sent_at``, as
    its claim recorded it): it is written as the row's latest outcome only
    while no other send began since, so a late answer never makes a newer
    send look finished. A send AADE did not answer is recorded as
    undecided either way (``mydata_unanswered_since``, from that send's
    start unless an earlier one is on record); a refused one leaves an
    earlier undecided send as it is.

    A receipt whose parcel is still with the store is sent again plainly.
    AADE's loss-of-connection indication (``transmissionFailure``,
    ``Invoice.transmission_failed_at``) belongs to a receipt with movement
    whose parcel left without a MARK because myDATA did not answer:
    stamped here when the parcel left before this answer while a send of it
    is undecided and none may still be in flight (the latest one ended:
    this one, one AADE answered, or one past its deadline,
    ``movement.send_in_flight``), whichever send owns the row's outcome;
    by ``movement.parcel_left_unregistered`` when it leaves after."""

    attempt = invoice.mydata_sent_at
    with transaction.atomic():
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        if locked.mydata_mark:
            return
        latest = locked.mydata_sent_at == attempt
        fields = []
        if code == ERROR_NO_ANSWER and attempt is not None:
            since = locked.mydata_unanswered_since
            if since is None or attempt < since:
                locked.mydata_unanswered_since = attempt
                fields.append("mydata_unanswered_since")
        if latest:
            locked.mydata_error_code = code[:10]
            locked.mydata_error_message = message or ""
            fields += [
                "mydata_error_code",
                "mydata_error_message",
                "updated_at",
            ]
        if fields:
            locked.save(update_fields=fields)
        if stamp_if_left_unregistered(locked):
            invoice.transmission_failed_at = locked.transmission_failed_at
    if latest:
        invoice.mydata_error_code = code[:10]
        invoice.mydata_error_message = message or ""
    invoice.mydata_unanswered_since = locked.mydata_unanswered_since


def in_flight_error(invoice: Any) -> MyDataSendInFlight:
    """The send *invoice*'s row records may still be running: nothing is
    sent over it, and nothing replaces it, before its deadline; the sweep
    takes it up once the deadline passed with no answer."""
    return MyDataSendInFlight(
        f"A send of {invoice.document_number} to myDATA may still be running "
        f"until {invoice.mydata_send_deadline:%Y-%m-%d %H:%M:%S}; nothing is "
        "sent over it before then."
    )


def _settle_the_last_send(locked: Any, verdict: MarkLookup | None) -> list[str]:
    """The send *locked* records last (``mydata_sent_at``) is about to be
    replaced: by a new send, or by a refusal of one built but never sent.
    The caller has checked it is the send this sender's lookup covered.
    Nothing registered under its uid (*verdict* ``ABSENT``) decides it and
    every earlier one; otherwise a send that may still be held (no answer,
    or none on record; or 228, AADE's answer that it holds the uid, whose
    MARK was not found) is kept as undecided
    (``mydata_unanswered_since``), so no later error can hide it. Returns
    the fields written."""

    if verdict is MarkLookup.ABSENT:
        if locked.mydata_unanswered_since is None:
            return []
        locked.mydata_unanswered_since = None
        return ["mydata_unanswered_since"]
    may_be_held = locked.mydata_error_code == ERROR_DUPLICATE_UID or (
        locked.mydata_status == MyDataStatus.SUBMITTED
        and locked.mydata_error_code in ("", ERROR_NO_ANSWER)
    )
    if locked.mydata_unanswered_since is None and may_be_held:
        locked.mydata_unanswered_since = locked.mydata_sent_at
        return ["mydata_unanswered_since"]
    return []


def persist_lookup_refusal(invoice: Any, *, message: str) -> None:
    """Record that AADE refused the credentials the lookup of *invoice*'s
    MARK asked with, keeping its last send's outcome (``mydata_error_code``)
    and whether a send of it is undecided: the document may still be
    registered. Staff read why (``mydata_error_message``), and the touch
    spaces the sweep's next try by ``MYDATA_RETRY_AFTER_MINUTES``, which
    registers it once the store's credentials work again. Written only
    while the row records the send the lookup was about: a send that began
    since, or a registration, is left as it is."""
    with transaction.atomic():
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        if (
            locked.mydata_mark
            or locked.mydata_sent_at != invoice.mydata_sent_at
        ):
            return
        locked.mydata_error_message = message
        locked.save(update_fields=["mydata_error_message", "updated_at"])
    invoice.mydata_error_message = message


class SendClaim(Enum):
    """What :func:`persist_submission_intent` found under the row lock."""

    #: The intent is stored: send the document built.
    CLAIMED = "claimed"
    #: Another sender registered it: send nothing.
    REGISTERED = "registered"
    #: Its loss-of-connection stamp (``transmission_failed_at``) landed
    #: after the document was built: build it again from the row.
    STAMPED = "stamped"
    #: Another sender began a send after this one read the row, or AADE
    #: answered one that it holds the document: read it again, and look it
    #: up again, before building anything.
    ADVANCED = "advanced"
    #: The send the row records may still be running
    #: (``movement.send_in_flight``): send nothing now.
    IN_FLIGHT = "in_flight"
    #: The receipt it names is canceled, or a cancel of it is open: send
    #: nothing.
    RECEIPT_CANCELING = "receipt_canceling"


def persist_submission_intent(
    invoice: Any,
    *,
    uid: str,
    invoice_type: str,
    series: str,
    aa: int,
    issue_date: date,
    config: MyDataConfig,
    movement: dict[str, Any] | None = None,
    verdict: MarkLookup | None = None,
) -> SendClaim:
    """Lock + save the identity fields before the HTTP round-trip (the issue
    date among them: the uid holds it, and a return receipt's moves), and a
    receipt's movement indication with them (``Invoice.movement``, ``{}``
    for one sent plain), so the PDF registered after it prints what AADE
    received.

    Writes nothing when the row holds a MARK already (another sender
    registered it since this one read it: ``REGISTERED``, its registered
    state mirrored onto *invoice*), or when it was stamped as sent during
    a loss of connection after *invoice* was read (``STAMPED``, the stamp
    mirrored onto *invoice*): the document built from the stale copy
    misses ``transmissionFailure`` and is built again; so is one whose
    parcel left while a send of it has no answer and that nothing stamped
    yet, which this claim stamps first. The stamp lands
    only on a row whose send has no answer
    (``movement.unanswered_sends``), and this write starts a new send
    (``mydata_sent_at``), so once claimed it cannot land before the send.

    Each send is an attempt the row names by its start
    (``mydata_sent_at``), and this claim is a compare-and-set on it:
    another sender that began a send after *invoice* was read
    (``ADVANCED``) leaves this one to read the row and look it up again,
    since its lookup (*verdict*) said nothing of that send; so does AADE's
    answer since that it holds the document (error 228). A send the row
    records that may still be running (``IN_FLIGHT``, before its deadline
    with no answer on record) is never sent over: a lookup cannot decide
    it yet. Otherwise the verdict settles the send the row recorded before
    this one (:func:`_settle_the_last_send`), and this send's deadline
    (``mydata_send_deadline``) is its start plus the window *config* gives
    it now (``MyDataConfig.send_window``), never earlier than the one
    before: a send begun under a longer window may still register until
    then.

    A document that names a receipt (a credit, a return receipt) is judged and
    claimed under the order's row, where a cancel of the receipt is judged and
    written too (:func:`persist_cancel_intent`): one whose receipt is canceled,
    or has an open cancel, is not sent (``RECEIPT_CANCELING``)."""

    with transaction.atomic():
        if isinstance(invoice, RetailCredit | ReturnReceipt):
            Order.objects.select_for_update().get(pk=invoice.order_id)
            if (
                open_cancel.why_wait(invoice.invoice) is not None
                or Invoice.objects.filter(
                    pk=invoice.invoice_id, mydata_status=MyDataStatus.CANCELED
                ).exists()
            ):
                return SendClaim.RECEIPT_CANCELING
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        if locked.mydata_mark:
            _mirror_registration(invoice, locked)
            return SendClaim.REGISTERED
        if locked.mydata_sent_at != invoice.mydata_sent_at or (
            locked.mydata_error_code == ERROR_DUPLICATE_UID
            and invoice.mydata_error_code != ERROR_DUPLICATE_UID
        ):
            return SendClaim.ADVANCED
        now = timezone.now()
        if send_in_flight(locked, at=now):
            invoice.mydata_send_deadline = locked.mydata_send_deadline
            return SendClaim.IN_FLIGHT
        # Its parcel left while a send of it has no answer, and nothing
        # stamped it yet (a sender that stopped was still in flight when the
        # parcel left): stamped now, whoever sends it, and the document is
        # built again with the indication below.
        stamp_if_left_unregistered(locked)
        stamp = getattr(locked, "transmission_failed_at", None)
        if stamp != getattr(invoice, "transmission_failed_at", None):
            invoice.transmission_failed_at = stamp
            return SendClaim.STAMPED
        settled = _settle_the_last_send(locked, verdict)
        locked.mydata_uid = uid
        locked.mydata_invoice_type = invoice_type
        locked.mydata_series = series
        locked.mydata_aa = aa
        locked.issue_date = issue_date
        locked.mydata_status = MyDataStatus.SUBMITTED
        if locked.mydata_submitted_at is None:
            locked.mydata_submitted_at = now
        locked.mydata_sent_at = now
        locked.mydata_send_deadline = max(
            deadline
            for deadline in (
                locked.mydata_send_deadline,
                now + config.send_window,
            )
            if deadline is not None
        )
        locked.mydata_error_code = ""
        locked.mydata_error_message = ""
        fields = [
            "mydata_uid",
            "mydata_invoice_type",
            "mydata_series",
            "mydata_aa",
            "issue_date",
            "mydata_status",
            "mydata_submitted_at",
            "mydata_sent_at",
            "mydata_send_deadline",
            "mydata_error_code",
            "mydata_error_message",
            "updated_at",
            *settled,
        ]
        if movement is not None:
            locked.movement = movement
            fields.append("movement")
        locked.save(update_fields=fields)
    # Mirror onto the in-memory instance so the caller sees the
    # updated fields without re-fetching.
    invoice.mydata_uid = uid
    invoice.mydata_invoice_type = invoice_type
    invoice.mydata_series = series
    invoice.mydata_aa = aa
    invoice.issue_date = issue_date
    invoice.mydata_status = MyDataStatus.SUBMITTED
    invoice.mydata_sent_at = locked.mydata_sent_at
    invoice.mydata_send_deadline = locked.mydata_send_deadline
    invoice.mydata_unanswered_since = locked.mydata_unanswered_since
    invoice.mydata_error_code = ""
    invoice.mydata_error_message = ""
    if movement is not None:
        invoice.movement = movement
    return SendClaim.CLAIMED


def _mirror_registration(invoice: Any, locked: Any) -> None:
    """Copy a registered row's identifiers onto the caller's stale copy."""
    invoice.mydata_status = locked.mydata_status
    invoice.mydata_mark = locked.mydata_mark
    invoice.mydata_uid = locked.mydata_uid
    invoice.mydata_qr_url = locked.mydata_qr_url


def persist_success(
    invoice: Any,
    row: ResponseRow,
    *,
    uid: str,
    issue_date: date,
    movement: dict[str, Any] | None = None,
) -> None:
    """Record AADE's registration of the document as this send made it.

    The facts of the registered document are written whatever the row
    holds: its MARK, AADE's codes, and the uid, issue date and movement
    block this send carried, which is what AADE now holds even if an
    overlapping sender wrote others (a redated document) meanwhile. The
    status becomes CONFIRMED, unless the row was canceled in myDATA since (a
    MARK recovered by a lookup, then the cancel, while this answer was on its
    way): a cancellation is never undone."""

    with transaction.atomic():
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        fields = [
            "mydata_mark",
            "mydata_uid",
            "issue_date",
            "mydata_authentication_code",
            "mydata_qr_url",
            "mydata_unanswered_since",
            "updated_at",
        ]
        if not locked.mydata_mark:
            # A row registered already cleared its PDF then.
            _drop_the_unregistered_pdf(locked, fields)
        locked.mydata_mark = row.invoice_mark
        locked.mydata_uid = uid
        locked.issue_date = issue_date
        locked.mydata_authentication_code = row.authentication_code or ""
        locked.mydata_qr_url = row.qr_url or ""
        # AADE answered: no send of it is undecided any more.
        locked.mydata_unanswered_since = None
        if locked.mydata_status != MyDataStatus.CANCELED:
            locked.mydata_status = MyDataStatus.CONFIRMED
            locked.mydata_confirmed_at = timezone.now()
            locked.mydata_error_code = ""
            locked.mydata_error_message = ""
            fields += [
                "mydata_status",
                "mydata_confirmed_at",
                "mydata_error_code",
                "mydata_error_message",
            ]
        if movement is not None:
            locked.movement = movement
            fields.append("movement")
        locked.save(update_fields=fields)
    invoice.mydata_status = locked.mydata_status
    invoice.mydata_mark = row.invoice_mark
    invoice.mydata_uid = uid
    invoice.issue_date = issue_date
    invoice.mydata_qr_url = row.qr_url or ""
    if locked.keeps_pdf:
        invoice.document_file = locked.document_file.name or ""
    if movement is not None:
        invoice.movement = movement


def _drop_the_unregistered_pdf(locked: Any, fields: list[str]) -> None:
    """Clear the PDF *locked* holds from before its registration, in the
    save that records the MARK: it prints no MARK and no AADE QR, and
    nothing may hand it to the customer as the registered document
    (``Invoice.is_deliverable`` needs a stored PDF; the SHIPPED handler
    and a download read the row at any moment). The registration renders
    the registered one next (``order.tasks.send_invoice_to_mydata``), and
    a render that fails leaves a row with no PDF, which that task renders
    first when it runs again, with no second submission
    (``submit_document`` returns the MARK it holds). The file goes once
    the MARK is committed. A document that keeps no PDF
    (``MyDataRegistration.keeps_pdf``) has none to clear."""
    if not locked.keeps_pdf or not locked.document_file:
        return
    storage = locked.document_file.storage
    name = locked.document_file.name
    locked.document_file = ""
    fields.append("document_file")
    # robust: a file that cannot be removed is logged and left behind; the
    # registration it follows stands, and the send goes on to render the
    # registered PDF and email it.
    transaction.on_commit(lambda: storage.delete(name), robust=True)


def persist_failure(
    invoice: Any,
    *,
    code: str,
    message: str,
    before_sending: bool = False,
    verdict: MarkLookup | None = None,
) -> bool:
    """Record a refusal: REJECTED, with its code and message. Returns
    ``False``, writing nothing, when the row holds a MARK (another sender
    registered it): a registration is never demoted.

    The refusal belongs to one attempt: AADE's answer to the send *invoice*
    made, or, *before_sending*, our own refusal of a document built to
    replace the send the row records (its lookup's *verdict* settles that
    send, :func:`_settle_the_last_send`), which raises
    ``MyDataSendInFlight`` instead while that send may still be running, as
    a claim over it does. It is written only while the row
    names that attempt (``mydata_sent_at``): a send another sender began
    since owns the row's outcome, and this one is only raised.

    Error 228 answers that AADE holds the document under its uid, which
    decides every send of it (``mydata_unanswered_since`` is cleared; its
    MARK is recovered next). Any other refusal is of one document's content
    and says nothing of an earlier send AADE did not answer, which stays
    undecided until a lookup decides it."""

    with transaction.atomic():
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        if locked.mydata_mark:
            _mirror_registration(invoice, locked)
            return False
        if before_sending and send_in_flight(locked, at=timezone.now()):
            # The send it would replace may still be running: refusing a
            # document built over it would end the guard that keeps every
            # other sender off that send.
            raise in_flight_error(locked)
        fields = []
        if code == ERROR_DUPLICATE_UID and locked.mydata_unanswered_since:
            locked.mydata_unanswered_since = None
            fields.append("mydata_unanswered_since")
        if locked.mydata_sent_at == invoice.mydata_sent_at:
            if before_sending:
                fields += _settle_the_last_send(locked, verdict)
            locked.mydata_status = MyDataStatus.REJECTED
            locked.mydata_error_code = code[:10]
            locked.mydata_error_message = message or ""
            fields += [
                "mydata_status",
                "mydata_error_code",
                "mydata_error_message",
                "updated_at",
            ]
        if fields:
            locked.save(update_fields=fields)
    if locked.mydata_sent_at == invoice.mydata_sent_at:
        invoice.mydata_status = MyDataStatus.REJECTED
        invoice.mydata_error_code = code[:10]
        invoice.mydata_error_message = message or ""
    invoice.mydata_unanswered_since = locked.mydata_unanswered_since
    return True


def persist_error_only(invoice: Any, *, code: str, message: str) -> None:
    """Record an error on the invoice WITHOUT changing ``mydata_status``.

    Used when a CONFIRMED invoice's cancellation fails: the document is still
    validly transmitted at AADE, so it must not be flipped to REJECTED
    (G0262). A row canceled meanwhile keeps no error: its cancellation
    stands, whatever a later attempt was told.
    """

    with transaction.atomic():
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        if locked.mydata_status == MyDataStatus.CANCELED:
            return
        locked.mydata_error_code = code[:10]
        locked.mydata_error_message = message or ""
        locked.save(
            update_fields=[
                "mydata_error_code",
                "mydata_error_message",
                "updated_at",
            ]
        )
    invoice.mydata_error_code = code[:10]
    invoice.mydata_error_message = message or ""


def persist_withdrawn(document: Any, *, code: str, message: str) -> bool:
    """Close *document*, which AADE does not hold, as canceled: it is never
    sent, and its number is used. *code* and *message* say why. Returns
    ``False``, with nothing written, when it was registered or closed
    meanwhile."""
    with transaction.atomic():
        locked = (
            type(document)
            ._default_manager.select_for_update()
            .exclude(mydata_status=MyDataStatus.CANCELED)
            .filter(pk=document.pk, mydata_mark__isnull=True)
            .first()
        )
        if locked is None:
            return False
        locked.mydata_status = MyDataStatus.CANCELED
        locked.mydata_error_code = code
        locked.mydata_error_message = message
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
    return True


def persist_cancel_intent(document: Any) -> datetime | None:
    """A cancel of *document* is about to be sent: AADE may hold it canceled
    from now on (``mydata_cancel_unanswered_at``), whatever becomes of the
    answer, or of this process; and the platform asks about it again, if it had
    stopped (``cancel_held_for_staff_at``). Returns when the cancel before it
    was sent, if nothing decided that one.

    Written under the order's row: an act on the document that asked first
    (``order.accounting.open_cancel``) has committed, and a later one finds
    this. So a receipt is judged here: raises ``MyDataDocumentInForce``, with
    nothing written, while a credit or a return receipt of it is in force."""
    earlier = document.mydata_cancel_unanswered_at
    with transaction.atomic():
        Order.objects.select_for_update().get(pk=document.order_id)
        if isinstance(document, Invoice) and (
            in_force := open_cancel.in_force_of(document)
        ):
            raise MyDataDocumentInForce(in_force)
        document.cancel_held_for_staff_at = None
        _write_cancel_unanswered(document, timezone.now())
    return earlier


def persist_cancel_refused(document: Any, *, earlier: datetime | None) -> None:
    """AADE answered the cancel just sent, and did not make it: only one sent
    *earlier* may still have been made."""
    _write_cancel_unanswered(document, earlier)


def persist_not_canceled(document: Any) -> None:
    """AADE lists *document* and no cancellation of it, and no cancel of it can
    still land."""
    _write_cancel_unanswered(document, None)


def persist_cancel_question_answered(document: Any) -> None:
    """AADE listed *document*: the questions about its cancel no longer fail
    (``cancel_asks_failed_since``)."""
    if document.cancel_asks_failed_since is None:
        return
    document.cancel_asks_failed_since = None
    document.save(update_fields=["cancel_asks_failed_since", "updated_at"])


def _write_cancel_unanswered(document: Any, at: datetime | None) -> None:
    """The caller holds the document's claim (``cancel_claim``), so nobody
    else sends or decides a cancel of it meanwhile."""
    document.mydata_cancel_unanswered_at = at
    type(document)._default_manager.filter(pk=document.pk).update(
        mydata_cancel_unanswered_at=at,
        cancel_held_for_staff_at=document.cancel_held_for_staff_at,
        updated_at=timezone.now(),
    )


def record_cancellation(invoice: Any, *, cancellation_mark: int | None) -> None:
    """Record that AADE holds a cancellation of *invoice*: the answer to
    the cancel just sent, or one whose answer was lost, found by
    :func:`find_cancellation_mark`; ``None`` when AADE said that it holds one
    and never listed its MARK."""

    with transaction.atomic():
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        locked.mydata_status = MyDataStatus.CANCELED
        locked.mydata_cancellation_mark = cancellation_mark
        locked.mydata_cancel_unanswered_at = None
        locked.cancel_asks_failed_since = None
        locked.save(
            update_fields=[
                "mydata_status",
                "mydata_cancellation_mark",
                "mydata_cancel_unanswered_at",
                "cancel_asks_failed_since",
                "updated_at",
            ]
        )
    invoice.mydata_status = MyDataStatus.CANCELED
    invoice.mydata_cancellation_mark = cancellation_mark
    invoice.mydata_cancel_unanswered_at = None
    invoice.cancel_asks_failed_since = None


def persist_recovered_mark(invoice: Any, registered: TransmittedDoc) -> None:
    """Flip invoice to CONFIRMED with the MARK of the document
    ``RequestTransmittedDocs`` listed under its uid (*registered*), the
    same locked pattern as ``persist_success``. What the listing says of
    the registered document is kept: AADE's verification URL
    (``qrCodeUrl``, when it lists one), and the movement's start as AADE
    holds it (``dispatchDate``): the send that registered it may not be
    the one whose block the row holds (one redated after an ``ABSENT``
    lookup while an earlier send was still on its way). The uid it was found
    under is written with its MARK, and the issue date *invoice* had with
    that uid, for the same reason. The listing
    carries no authentication code. A row that holds a MARK already
    (registered, or canceled in myDATA since) is left as it is."""

    with transaction.atomic():
        locked = (
            type(invoice)
            ._default_manager.select_for_update()
            .get(pk=invoice.pk)
        )
        if locked.mydata_mark:
            _mirror_registration(invoice, locked)
            return
        locked.mydata_status = MyDataStatus.CONFIRMED
        locked.mydata_mark = registered.invoice_mark
        locked.mydata_uid = registered.uid
        locked.issue_date = invoice.issue_date
        locked.mydata_confirmed_at = timezone.now()
        locked.mydata_error_code = ""
        locked.mydata_error_message = ""
        locked.mydata_unanswered_since = None
        fields = [
            "mydata_status",
            "mydata_mark",
            "mydata_uid",
            "issue_date",
            "mydata_confirmed_at",
            "mydata_error_code",
            "mydata_error_message",
            "mydata_unanswered_since",
            "updated_at",
        ]
        if registered.qr_code_url:
            locked.mydata_qr_url = registered.qr_code_url
            fields.append("mydata_qr_url")
        stored = getattr(locked, "movement", None)
        if stored and registered.dispatch_date is not None:
            issued = ReceiptMovement.from_json(stored)
            if issued.dispatch_date != registered.dispatch_date:
                locked.movement = replace(
                    issued, dispatch_date=registered.dispatch_date
                ).as_json()
                fields.append("movement")
        _drop_the_unregistered_pdf(locked, fields)
        locked.save(update_fields=fields)
    invoice.mydata_status = MyDataStatus.CONFIRMED
    invoice.mydata_mark = registered.invoice_mark
    invoice.mydata_qr_url = locked.mydata_qr_url
    if locked.keeps_pdf:
        invoice.document_file = locked.document_file.name or ""
    if stored:
        invoice.movement = locked.movement
