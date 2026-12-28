"""Public service functions coordinating the myDATA submission flow.

These functions are the only things :mod:`order.tasks` and the admin
layer should call. They:

1. Resolve config (enabled + credentials) — no-op if disabled.
2. Build the XML payload from the invoice.
3. Optionally pre-validate against the pinned XSD.
4. POST the payload, classify the response.
5. Persist the AADE identifiers (MARK / UID / qrUrl) on the invoice
   row with ``select_for_update`` so retries / concurrent webhook
   deliveries don't race.

Error handling:
- Transport errors (5xx, 429, network) bubble as ``MyDataTransportError``
  — caller's Celery task retries them.
- Auth errors bubble as ``MyDataAuthError`` — not retryable.
- Row-level ``ValidationError`` / ``XMLSyntaxError`` from AADE become
  ``MyDataValidationError`` — terminal; invoice stays ``REJECTED``.
- Error 228 (duplicate uid) triggers the Tier A.5 recovery path:
  ``recover_mark_for_document`` queries ``RequestTransmittedDocs`` and
  writes the existing MARK back if exactly one matching doc is found.
  If recovery fails for any reason the invoice stays ``REJECTED`` and
  the caller falls back to the existing manual-reconciliation path.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from django.conf import settings
from django.utils import timezone
from xmlschema import XMLSchemaValidationError

from order.accounting.movement import (
    receipt_movement,
    refused_for_its_content,
)
from order.accounting.mydata import config as mydata_config
from order.accounting.mydata.builder import (
    build_credit_xml,
    build_receipt_xml,
    build_return_xml,
)
from order.accounting.mydata.client import MyDataClient
from order.accounting.mydata.config import resolve_issuer_vat
from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataDuplicateError,
    MyDataNotListedError,
    MyDataReceiptCanceling,
    MyDataSendInFlight,
    MyDataTransportError,
    MyDataValidationError,
)
from order.accounting.mydata.lookup import (
    find_cancellation_mark,
    held_under_its_uid,
    look_up_before_sending,
    recover_mark_for_document,
)
from order.accounting.mydata.parser import ResponseRow, parse_response_doc
from order.accounting.mydata.persistence import (
    SendClaim,
    in_flight_error,
    persist_cancel_intent,
    persist_cancel_question_answered,
    persist_cancel_refused,
    persist_error_only,
    persist_failure,
    persist_not_canceled,
    persist_send_error,
    persist_submission_intent,
    persist_success,
    record_cancellation,
)
from order.accounting.mydata.types import (
    ERROR_ALREADY_CANCELED,
    ERROR_DUPLICATE_UID,
    ERROR_MARK_NOT_FOUND,
    ERROR_NO_ANSWER,
    ERROR_PICKUP_POINT_UNKNOWN,
    Canceled,
    CancelNotKnown,
    CancelVerdict,
    MarkLookup,
    NotCanceled,
)
from order.accounting.mydata.validator import validate_invoice_doc
from order.models.invoice import Invoice, MyDataStatus
from order.models.retail_credit import RetailCredit
from order.models.return_receipt import ReturnReceipt
from shipping.interfaces import PickupPointUnknown

logger = logging.getLogger(__name__)


def submit_document(invoice: Any) -> ResponseRow | None:
    """Submit ``invoice`` to AADE ``SendInvoices``.

    Returns the parsed :class:`ResponseRow` on success (MARK + qrUrl
    persisted on the invoice). Returns ``None`` when myDATA is not
    enabled / not configured — callers treat this as "integration off",
    NOT as failure.

    Raises one of the :class:`MyDataError` subclasses when the
    submission definitively failed.

    A MARK is AADE's registration and nothing undoes it: every write below
    re-reads the row under its lock and leaves a row that holds one as it
    is, returning it as registered (:func:`_registered_row`). Several
    senders may overlap (the task's retry chain, the sweep, staff, the
    SHIPPED trigger); they send the same uid, AADE registers one and
    answers the others with error 228, and none of them can demote the
    registered row to REJECTED or SUBMITTED.
    """
    if invoice.mydata_mark:
        # Already transmitted (it has a MARK): re-submitting would only be
        # answered with 228. Return the existing identifiers as a
        # synthetic Success so the caller treats it as already-done
        # (idempotent), mirroring the 228-recovery path (G0262).
        return _registered_row(invoice)

    config = mydata_config.load_config()
    if not config.is_ready():
        logger.debug(
            "myDATA integration not ready (enabled=%s, creds present=%s). "
            "Skipping submit for invoice %s.",
            config.enabled,
            bool(config.user_id and config.subscription_key),
            invoice.document_number,
        )
        return None

    issuer_vat = resolve_issuer_vat()
    if not issuer_vat:
        raise MyDataValidationError(
            "INVOICE_SELLER_VAT_ID is empty — cannot submit to myDATA. "
            "Fill it in via Settings admin first.",
            code="MISSING_SELLER_VAT",
        )

    look_up = True
    while True:
        if look_up:
            verdict = look_up_before_sending(
                invoice, config=config, issuer_vat=issuer_vat
            )
            if verdict is MarkLookup.FOUND:
                return _registered_row(invoice)
            if held_under_its_uid(invoice):
                raise MyDataDuplicateError(
                    invoice.mydata_error_message, code=ERROR_DUPLICATE_UID
                )
            look_up = False
        try:
            built = _build_document(
                invoice,
                config=config,
                issuer_vat=issuer_vat,
                nothing_registered=verdict is MarkLookup.ABSENT,
            )
        except ValueError as exc:
            # Unsupported VAT rate or malformed invoice_number — bad
            # master data, not transient. Record as a terminal validation
            # failure so the admin UI surfaces the reason rather than
            # retrying 5 times and then burying the error. A pickup point
            # the carrier's catalogue lacks has its own code: the sweep
            # builds it again once a sync may have added it.
            code = (
                ERROR_PICKUP_POINT_UNKNOWN
                if isinstance(exc, PickupPointUnknown)
                else "BUILD"
            )
            if not persist_failure(
                invoice,
                code=code,
                message=f"Failed to build myDATA payload: {exc}",
                before_sending=True,
                verdict=verdict,
            ):
                return _registered_row(invoice)
            raise MyDataValidationError(str(exc), code=code) from exc

        try:
            validate_invoice_doc(built.xml_bytes)
        except XMLSchemaValidationError as exc:
            # XSD validation error is terminal: the payload does not
            # match the pinned schema. Fall into the same rejection
            # bucket as a server-side ValidationError so ops can see
            # the reason in the admin instead of a zombie SUBMITTED row.
            if not persist_failure(
                invoice,
                code="XSD",
                message=f"Local XSD validation failed: {exc}",
                before_sending=True,
                verdict=verdict,
            ):
                return _registered_row(invoice)
            raise MyDataValidationError(str(exc), code="XSD") from exc

        # The movement block this send carries, stored with it: ``{}`` for
        # a receipt sent plain (its dispatch point cleared since a block
        # was stored), so the row never keeps a block AADE was not sent.
        # Only a receipt stores one.
        movement = (
            (built.movement.as_json() if built.movement else {})
            if isinstance(invoice, Invoice)
            else None
        )
        # Persist UID + request-scope identity BEFORE the HTTP call so a
        # transport failure leaves enough state to recover on retry.
        claim = persist_submission_intent(
            invoice,
            uid=built.uid,
            invoice_type=built.invoice_type,
            series=built.series,
            aa=built.aa,
            issue_date=built.issue_date,
            movement=movement,
            verdict=verdict,
            config=config,
        )
        if claim is SendClaim.REGISTERED:
            # Another sender registered it since this one read the row.
            return _registered_row(invoice)
        if claim is SendClaim.CLAIMED:
            break
        if claim is SendClaim.IN_FLIGHT:
            raise in_flight_error(invoice)
        if claim is SendClaim.RECEIPT_CANCELING:
            raise MyDataReceiptCanceling(
                f"The receipt that {invoice.document_number} names is "
                "canceled in myDATA, or a cancel of it is open."
            )
        if claim is SendClaim.ADVANCED:
            # Another sender began a send since this one read the row: its
            # lookup said nothing of that send, so the row is read again
            # and looked up again before anything is built.
            invoice.refresh_from_db()
            look_up = True
        # SendClaim.STAMPED: the parcel left unregistered while this
        # sender looked its MARK up, so the document it built lacks the
        # loss-of-connection indication (and may carry a redated start).
        # The stamp is set once, so it is built again at most once.

    client = MyDataClient(config)
    if _began_too_late(invoice.mydata_sent_at, config):
        # This sender stalled between its claim and here. Its deadline
        # counts from the claim, and once it passed another sender may find
        # nothing registered and send the document anew, a return receipt
        # under another uid: a request begun late could register beside it.
        # Not sent, the row stays as a stopped sender leaves it.
        raise MyDataSendInFlight(
            f"The send of {invoice.document_number} to myDATA was claimed at "
            f"{invoice.mydata_sent_at:%Y-%m-%d %H:%M:%S} and never started; "
            "nothing is sent this late."
        )
    try:
        response = parse_response_doc(client.send_invoices(built.xml_bytes))
    except MyDataTransportError as exc:
        # No answer, or none that can be read (an empty or cut-off body).
        persist_send_error(invoice, code=ERROR_NO_ANSWER, message=exc.message)
        raise
    except MyDataAuthError as exc:
        # AADE refused the credentials, so the document was not taken in:
        # recorded, so the sweep leaves it to staff instead of resending it
        # as a send whose answer was lost.
        persist_send_error(invoice, code=exc.code, message=exc.message)
        raise
    row = response.first()

    if row.is_success:
        persist_success(
            invoice,
            row,
            uid=built.uid,
            issue_date=built.issue_date,
            movement=movement,
        )
        return row

    # AADE explicitly distinguishes ``XMLSyntaxError`` from
    # ``ValidationError`` but both are terminal for our flow — we
    # collapse them into a single rejected state with the first
    # error code preserved.
    code, message = row.refusal

    if code == ERROR_DUPLICATE_UID:
        # Tier A.5 recovery: AADE already has this uid registered under
        # a MARK, from a send whose answer we never read or from another
        # sender. A row another sender registered meanwhile is returned
        # as it is; otherwise the error is persisted (REJECTED + uid, so
        # recover_mark_for_document can use the uid) and the MARK is
        # recovered via RequestTransmittedDocs.
        if not persist_failure(invoice, code=code, message=message):
            return _registered_row(invoice)
        if recover_mark_for_document(
            invoice, config=config, issuer_vat=issuer_vat
        ):
            return _registered_row(invoice)
        raise MyDataDuplicateError(message, code=code)

    if row.status_code == "TechnicalError":
        # AADE gateway fault — includes the empty-200 body the parser
        # synthesises into a TechnicalError row (auth/routing hiccups).
        # This is a TRANSPORT fault, not a terminal document rejection:
        # do NOT ``persist_failure`` (which would flip the invoice to
        # REJECTED and skip all retries). Leave ``mydata_status=SUBMITTED``
        # and raise the retryable transport error so the Celery task's
        # backoff and the manual-resubmit path keep working (G0260).
        persist_send_error(
            invoice,
            code=ERROR_NO_ANSWER,
            message=message or "AADE TechnicalError",
        )
        raise MyDataTransportError(message or "AADE TechnicalError", code=code)

    if not persist_failure(invoice, code=code, message=message):
        return _registered_row(invoice)
    raise MyDataValidationError(message, code=code)


def _began_too_late(claimed_at: datetime, config: Any) -> bool:
    """Whether the sender that claimed a request at *claimed_at* stalled past
    the time the request may take (``MyDataConfig.request_window``): what is
    concluded of it after ``send_window`` counts on its having ended."""
    return timezone.now() - claimed_at > config.request_window


def _registered_row(invoice: Any) -> ResponseRow:
    """A synthetic Success for a document that holds its MARK already (a
    send before this one registered it, or the 228 recovery found it), so
    the caller treats it as registered and chains what follows."""
    return ResponseRow(
        index=0,
        status_code="Success",
        invoice_uid=invoice.mydata_uid or "",
        invoice_mark=invoice.mydata_mark,
    )


def cancel_document(invoice: Any) -> ResponseRow | None:
    """Cancel a previously-submitted invoice via ``CancelInvoice``.

    Only valid when the invoice has an ``mydata_mark`` — we don't
    support cancelling a document that was never transmitted. Returns
    ``None`` when myDATA is off; raises on AADE failure.

    That it was sent is on the row before it leaves
    (``mydata_cancel_unanswered_at``), and stays there while no answer decided
    it: a timeout, a gateway fault, a process that stopped, and error 251,
    which says that an earlier cancel was made. :func:`decide_cancel` finds
    out. The caller holds the document's claim (``cancel_claim``).

    A receipt is not canceled while a credit or a return receipt of it is in
    force (``MyDataDocumentInForce``, :func:`persist_cancel_intent`).
    """
    if not invoice.mydata_mark:
        raise MyDataValidationError(
            "Cannot cancel — invoice has no MARK (never transmitted).",
            code="NO_MARK",
        )

    config = mydata_config.load_config()
    if not config.is_ready():
        return None
    if _aade_said_canceled(invoice):
        # It would say it again, and when it was first asked would be lost.
        raise MyDataValidationError(
            invoice.mydata_error_message, code=ERROR_ALREADY_CANCELED
        )

    client = MyDataClient(config)
    earlier = persist_cancel_intent(invoice)
    if _began_too_late(invoice.mydata_cancel_unanswered_at, config):
        # Once its window passed the sweep may have found no cancel and let
        # everything that waited for that go on. Not sent, the row stays as a
        # stopped sender leaves it, and the retry judges the document again.
        raise MyDataTransportError(
            f"The cancel of {invoice.document_number} stalled before it was "
            "sent; nothing is sent this late."
        )
    try:
        response_bytes = client.cancel_invoice(invoice.mydata_mark)
    except MyDataAuthError:
        # Refused at the door: the cancel was not taken in.
        persist_cancel_refused(invoice, earlier=earlier)
        raise
    response = parse_response_doc(response_bytes)
    row = response.first()

    if row.is_success and row.cancellation_mark:
        record_cancellation(invoice, cancellation_mark=row.cancellation_mark)
        return row

    code, message = row.refusal
    if row.status_code != "TechnicalError" and code != ERROR_ALREADY_CANCELED:
        persist_cancel_refused(invoice, earlier=earlier)

    if row.status_code == "TechnicalError" or (
        code == ERROR_MARK_NOT_FOUND and _registered_moments_ago(invoice)
    ):
        # Transient AADE gateway fault — retryable, not a terminal
        # rejection. See ``submit_invoice`` for the full rationale (G0260).
        # So is a document the cancel cannot see yet: AADE answers 301
        # to a cancel sent right after the registration.
        raise MyDataTransportError(message or "AADE TechnicalError", code=code)

    # A FAILED cancellation must NOT flip the invoice from CONFIRMED to
    # REJECTED — it is still validly transmitted at AADE; only the cancel
    # attempt failed. Record the error without touching mydata_status (G0262).
    persist_error_only(invoice, code=code, message=message)
    raise MyDataValidationError(message, code=code)


def decide_cancel(document: Any) -> CancelVerdict:
    """Ask AADE what became of the cancels of *document*, record it, and say
    it. Not known, with nothing recorded, while

    - a cancel was sent within ``MyDataConfig.send_window``: it can still land;
    - AADE answered that the document is canceled already (error 251) and lists
      no cancellation: it comes later. After ``MYDATA_CANCEL_ASK_HOURS`` its
      word is enough.

    Raises as :func:`find_cancellation_mark`, with nothing decided. The caller
    holds the document's claim."""
    sent_at = document.mydata_cancel_unanswered_at
    asked_at = timezone.now()
    aade_said_canceled = _aade_said_canceled(document)
    asked_long_enough = sent_at is not None and asked_at - sent_at > timedelta(
        hours=settings.MYDATA_CANCEL_ASK_HOURS
    )
    try:
        cancellation_mark = find_cancellation_mark(document)
    except MyDataNotListedError:
        if not (aade_said_canceled and asked_long_enough):
            raise
        cancellation_mark = None
    else:
        persist_cancel_question_answered(document)
    if cancellation_mark is not None or (
        aade_said_canceled and asked_long_enough
    ):
        record_cancellation(document, cancellation_mark=cancellation_mark)
        return Canceled(cancellation_mark)
    if sent_at is None:
        return NotCanceled()
    if (
        aade_said_canceled
        or asked_at - sent_at <= mydata_config.load_config().send_window
    ):
        return CancelNotKnown()
    persist_not_canceled(document)
    return NotCanceled()


def _aade_said_canceled(document: Any) -> bool:
    """Whether AADE's last word on a cancel of *document* was that it is
    canceled already, with its MARK still to be found."""
    return (
        document.mydata_cancel_unanswered_at is not None
        and document.mydata_error_code == ERROR_ALREADY_CANCELED
    )


def _registered_moments_ago(document: Any) -> bool:
    """Whether AADE registered *document* (``mydata_confirmed_at``) within
    ``MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES``: the time a cancel may be
    answered 301 because AADE does not show it the document yet. A row
    with no registration time is past it."""
    registered = document.mydata_confirmed_at
    return registered is not None and timezone.now() - registered <= (
        timedelta(minutes=settings.MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES)
    )


def return_issue_date(
    receipt: ReturnReceipt, *, nothing_registered: bool
) -> date:
    """The issue date *receipt* is sent with: today, for AADE takes a 10.2
    only on its issue date (error 238, its sandbox, 2026-12-23), and one it
    never registered was issued to nobody.

    The date is part of the uid, so one that may be registered as it was
    sent keeps its own until AADE answers or lists nothing under it
    (*nothing_registered*): the rule a receipt's movement date follows
    (``movement.receipt_movement``). Sent with a past date meanwhile it is
    answered 238, or 228 when AADE holds it, and the sweep takes one answered
    238 up again (``returns.queue_unfinished_returns``)."""
    if (
        receipt.mydata_status == MyDataStatus.NOT_SENT
        or nothing_registered
        or refused_for_its_content(receipt)
    ):
        return timezone.localdate()
    return receipt.issue_date


def _build_document(
    invoice: Any, *, config: Any, issuer_vat: str, nothing_registered: bool
):
    """Build the payload for the document: a credit (11.4) for a
    :class:`RetailCredit`, the receipt of a returned parcel (10.2) for a
    :class:`ReturnReceipt`, otherwise the order's receipt (11.1), with its
    movement indication when the order moves through a carrier
    (``order.accounting.movement``; a ``ValueError`` there is a terminal
    BUILD failure like any other)."""
    if isinstance(invoice, RetailCredit):
        return build_credit_xml(
            invoice,
            issuer_vat=issuer_vat,
            issuer_country="GR",
            branch=config.issuer_branch,
            series_prefix=config.credit_series_prefix,
        )
    if isinstance(invoice, ReturnReceipt):
        return build_return_xml(
            invoice,
            issue_date=return_issue_date(
                invoice, nothing_registered=nothing_registered
            ),
            issuer_vat=issuer_vat,
            issuer_country="GR",
            branch=config.issuer_branch,
            series_prefix=config.return_series_prefix,
        )
    return build_receipt_xml(
        invoice,
        issuer_vat=issuer_vat,
        issuer_country="GR",
        branch=config.issuer_branch,
        series_prefix=config.invoice_series_prefix,
        movement=receipt_movement(
            invoice, nothing_registered=nothing_registered
        ),
    )
