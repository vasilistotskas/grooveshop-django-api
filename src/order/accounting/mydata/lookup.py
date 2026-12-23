"""Asking AADE what it holds of a document we may have sent
(``RequestTransmittedDocs``): its MARK, its cancellation and its QR
address.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

from django.utils import timezone

from order.accounting.mydata import config as mydata_config
from order.accounting.mydata.client import MyDataClient
from order.accounting.mydata.config import MyDataConfig, resolve_issuer_vat
from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataNotListedError,
    MyDataTransportError,
)
from order.accounting.mydata.parser import (
    RequestedDocResult,
    parse_requested_doc,
)
from order.accounting.mydata.persistence import (
    persist_lookup_refusal,
    persist_recovered_mark,
)
from order.accounting.mydata.types import ERROR_DUPLICATE_UID, MarkLookup
from order.models.invoice import MyDataStatus
from order.models.return_receipt import ReturnReceipt

logger = logging.getLogger(__name__)


def held_under_its_uid(document: Any) -> bool:
    """Whether AADE answered that it holds *document*, a return receipt, under
    the uid on its row (error 228), and its MARK was not found. Nothing of it
    is ever sent again: its issue date, and with it its uid, follows the day it
    is sent, so a second send would register a second document. A receipt or a
    credit keeps its uid, so sent again it is only answered 228 again."""
    return (
        isinstance(document, ReturnReceipt)
        and document.mydata_status == MyDataStatus.REJECTED
        and document.mydata_error_code == ERROR_DUPLICATE_UID
    )


def look_up_before_sending(
    invoice: Any, *, config: MyDataConfig, issuer_vat: str
) -> MarkLookup | None:
    """Look the MARK of *invoice* up before it is built and sent again, when
    it may be registered: its latest send has no answer yet (SUBMITTED, with
    a uid: unanswered, or its sender stopped mid-request), or an earlier one
    went unanswered and nothing decided it since
    (``mydata_unanswered_since``, whatever refused a later send), or AADE
    said it holds it (:func:`held_under_its_uid`). ``None`` when nothing of
    it can be registered. Asked with the *config* and *issuer_vat* the resend
    goes with.

    Finding nothing decides only sends that could no longer register when
    AADE was asked: before the row's deadline (``mydata_send_deadline``,
    the latest any of its sends may still land) one may still register
    after the listing was read, so the verdict is ``UNKNOWN`` then. What the lookup concludes of the send the row
    records (``mydata_sent_at``) is written with the next write that
    replaces it (:func:`_settle_the_last_send`), and only if no other send
    began since."""

    if not invoice.mydata_uid or (
        invoice.mydata_status != MyDataStatus.SUBMITTED
        and invoice.mydata_unanswered_since is None
        and not held_under_its_uid(invoice)
    ):
        return None
    asked_at = timezone.now()
    try:
        verdict = look_up_mark(invoice, config=config, issuer_vat=issuer_vat)
    except MyDataAuthError as exc:
        # AADE refused the credentials the lookup asked with: that says
        # nothing of the document, which stays as it is (and stamped when
        # its parcel leaves).
        persist_lookup_refusal(invoice, message=exc.message)
        raise
    if (
        verdict is MarkLookup.ABSENT
        and invoice.mydata_send_deadline is not None
        and asked_at < invoice.mydata_send_deadline
    ):
        return MarkLookup.UNKNOWN
    return verdict


def find_cancellation_mark(invoice: Any) -> int | None:
    """The MARK of the cancellation AADE holds for *invoice*, or ``None``
    when AADE holds none: ``RequestTransmittedDocs`` lists the document
    with its ``cancelledByMark`` once it is canceled, and a cancellation of
    it in ``cancelledInvoicesDoc`` (myDATA REST API v2.0.2, §4.2.7 and
    §6.2).

    The search starts at the document's own MARK and is bounded by its
    issue date (:func:`_issue_window`, as the 228 recovery's), never by a
    page count: on a busy VAT the documents issued after it that day are
    the only other rows, and every page of them is read.

    Asked before a canceled order's receipt goes to the credit path, so a
    cancel whose answer was lost never ends as a cancellation and a
    credit. Raises ``MyDataTransportError`` when AADE cannot be asked, and
    ``MyDataNotListedError`` (one of them) when it answers without listing
    the document at all (nothing can be concluded).
    """
    config = mydata_config.load_config()
    issuer_vat = resolve_issuer_vat()
    if not (config.is_ready() and issuer_vat and invoice.mydata_mark):
        raise MyDataTransportError(
            "myDATA cannot be asked about the document now."
        )
    date_from, date_to = _issue_window(invoice.issue_date)
    listed = False
    for page in _requested_pages(
        MyDataClient(config),
        entity_vat_number=issuer_vat,
        after_mark=invoice.mydata_mark - 1,
        date_from=date_from,
        date_to=date_to,
    ):
        if invoice.mydata_mark in page.cancellations:
            return page.cancellations[invoice.mydata_mark]
        for doc in page.docs:
            if doc.invoice_mark != invoice.mydata_mark:
                continue
            if doc.cancelled_by_mark:
                return doc.cancelled_by_mark
            listed = True
    if not listed:
        raise MyDataNotListedError(
            f"myDATA does not list the document with MARK "
            f"{invoice.mydata_mark} issued on {invoice.issue_date}."
        )
    return None


def recover_qr_url(invoice: Any) -> str:
    """AADE's QR address of a registered *invoice* whose row holds none (its
    MARK was recovered from a listing that carried none), looked for in
    ``RequestTransmittedDocs`` again and stored. Empty when AADE lists none.
    Raises ``MyDataTransportError`` when AADE cannot be asked."""
    config = mydata_config.load_config()
    date_from, date_to = _issue_window(invoice.issue_date)
    for page in _requested_pages(
        MyDataClient(config),
        entity_vat_number=resolve_issuer_vat(),
        after_mark=invoice.mydata_mark - 1,
        date_from=date_from,
        date_to=date_to,
    ):
        for doc in page.docs:
            if doc.invoice_mark == invoice.mydata_mark and doc.qr_code_url:
                invoice.mydata_qr_url = doc.qr_code_url
                invoice.save(update_fields=["mydata_qr_url", "updated_at"])
                return doc.qr_code_url
    return ""


def _issue_window(issue_date: date) -> tuple[date, date]:
    """The ``RequestTransmittedDocs`` date window of a document: a day
    either side of its issue date. AADE filters on the issue date, and the
    margin covers a timezone edge without reading weeks of history."""
    return issue_date - timedelta(days=1), issue_date + timedelta(days=1)


def _requested_pages(
    client: MyDataClient, **query: Any
) -> Iterator[RequestedDocResult]:
    """Every page ``RequestTransmittedDocs`` lists for *query*, following
    its continuation token to the end. The query (a MARK and a date window)
    is what bounds the read, never a page count, so a busy VAT is read
    whole. A token AADE hands back a second time would loop forever: that
    raises ``MyDataTransportError``, as any other answer that cannot be
    used."""
    seen: set[tuple[str | None, str | None]] = set()
    token: tuple[str | None, str | None] = (None, None)
    while True:
        page = parse_requested_doc(
            client.request_transmitted_docs(
                **query,
                next_partition_key=token[0],
                next_row_key=token[1],
            )
        )
        yield page
        token = (page.next_partition_key, page.next_row_key)
        if token == (None, None):
            return
        if token in seen:
            raise MyDataTransportError(
                "myDATA repeated a continuation token of "
                "RequestTransmittedDocs."
            )
        seen.add(token)


def recover_mark_for_document(
    invoice: Any,
    *,
    config: MyDataConfig | None = None,
    issuer_vat: str | None = None,
) -> bool:
    """Attempt to recover a MARK for an invoice that received error 228.

    Error 228 means AADE already has our ``uid`` registered under a MARK
    (from a prior successful transmission whose response we never
    received). Returns ``True`` when the MARK was recovered and the
    invoice flipped to ``CONFIRMED`` (:func:`look_up_mark`), ``False``
    otherwise; the caller (``send_invoice_to_mydata``) keeps the existing
    ``REJECTED`` state and manual-reconciliation path then. The send that
    got the 228 passes its own *config* and *issuer_vat*.
    """
    return (
        look_up_mark(invoice, config=config, issuer_vat=issuer_vat)
        is MarkLookup.FOUND
    )


def look_up_mark(
    invoice: Any,
    *,
    config: MyDataConfig | None = None,
    issuer_vat: str | None = None,
) -> MarkLookup:
    """Ask AADE whether it holds *invoice* under its uid:
    ``RequestTransmittedDocs`` scoped to the invoice's issue date ± 1 day
    and our entity VAT, and the single transmitted doc whose ``uid``
    matches ``invoice.mydata_uid``.

    SAFETY CONTRACT — the MARK is only written when ALL of:
      1. Exactly one transmitted doc matches the invoice's uid.
      2. That doc has a non-None ``invoiceMark``.
    A wrong MARK must be impossible.

    ``ABSENT`` only when the whole window was read and no document has
    the uid. ``UNKNOWN`` in every other case: config not ready, no uid,
    VAT or issue date to look up with, a transport error during the
    query, several matches (a uid collision, which should never happen),
    or a match without a MARK.

    A lookup made for a send asks with that send's *config* and
    *issuer_vat*, so it reads the AADE environment and VAT the send goes
    to; a lookup on its own reads them now.
    """
    uid_to_find = getattr(invoice, "mydata_uid", "") or ""
    if not uid_to_find:
        logger.warning(
            "recover_mark_for_invoice: invoice pk=%s has no mydata_uid "
            "— cannot query RequestTransmittedDocs",
            invoice.pk,
        )
        return MarkLookup.UNKNOWN

    if config is None:
        config = mydata_config.load_config()
    if not config.is_ready():
        logger.debug(
            "recover_mark_for_invoice: myDATA not ready, skipping recovery "
            "for invoice pk=%s",
            invoice.pk,
        )
        return MarkLookup.UNKNOWN

    if issuer_vat is None:
        issuer_vat = resolve_issuer_vat()
    if not issuer_vat:
        logger.warning(
            "recover_mark_for_invoice: INVOICE_SELLER_VAT_ID is empty, "
            "cannot scope RequestTransmittedDocs query for invoice pk=%s",
            invoice.pk,
        )
        return MarkLookup.UNKNOWN

    # Scope the query as narrowly as possible: ±1 day around the invoice
    # issue date. AADE's date filter uses the document issue date so a
    # ±1-day window covers any timezone edge cases without pulling in
    # unrelated documents from weeks of history.
    issue_date = getattr(invoice, "issue_date", None)
    if issue_date is None:
        logger.warning(
            "recover_mark_for_invoice: invoice pk=%s has no issue_date, "
            "cannot scope the date window",
            invoice.pk,
        )
        return MarkLookup.UNKNOWN

    date_from, date_to = _issue_window(issue_date)

    # Every page of the window: it is bounded by the issue date, so a busy
    # VAT is read whole instead of being cut off after a page count.
    try:
        all_docs = [
            doc
            for page in _requested_pages(
                MyDataClient(config),
                entity_vat_number=issuer_vat,
                date_from=date_from,
                date_to=date_to,
            )
            for doc in page.docs
        ]
    except MyDataTransportError as exc:
        logger.warning(
            "recover_mark_for_invoice: transport error querying "
            "RequestTransmittedDocs for invoice pk=%s uid=%s: %s",
            invoice.pk,
            uid_to_find,
            exc,
        )
        # Do NOT re-raise — caller keeps REJECTED + logs.
        return MarkLookup.UNKNOWN

    # SAFETY: require exactly one match for our uid.
    matches = [d for d in all_docs if d.uid == uid_to_find]

    if len(matches) == 0 and any(not doc.uid for doc in all_docs):
        # A listed document without a uid (AADE's ``uid`` is optional in
        # ``AadeBookInvoiceType``) may be this one: nothing can be
        # concluded, and ABSENT would redate a document AADE may hold.
        logger.warning(
            "recover_mark_for_invoice: uid=%s not found, but the window "
            "%s–%s lists documents without a uid; invoice pk=%s may be "
            "one of them.",
            uid_to_find,
            date_from,
            date_to,
            invoice.pk,
        )
        return MarkLookup.UNKNOWN

    if len(matches) == 0:
        logger.warning(
            "recover_mark_for_invoice: uid=%s not found in "
            "RequestTransmittedDocs window %s–%s for invoice pk=%s "
            "(retrieved %d docs).",
            uid_to_find,
            date_from,
            date_to,
            invoice.pk,
            len(all_docs),
        )
        return MarkLookup.ABSENT

    if len(matches) > 1:
        # uid collision — should be mathematically impossible (SHA-1
        # over the seven-field tuple), but we must not silently pick
        # one arbitrarily.
        logger.error(
            "recover_mark_for_invoice: uid=%s matched %d docs in "
            "RequestTransmittedDocs (expected 1). Refusing to write "
            "any MARK for invoice pk=%s to avoid data corruption.",
            uid_to_find,
            len(matches),
            invoice.pk,
        )
        return MarkLookup.UNKNOWN

    matched = matches[0]
    if matched.invoice_mark is None:
        logger.warning(
            "recover_mark_for_invoice: uid=%s matched but invoiceMark "
            "is None for invoice pk=%s. Keeping REJECTED state.",
            uid_to_find,
            invoice.pk,
        )
        return MarkLookup.UNKNOWN

    # All safety checks passed — write the recovered MARK.
    logger.info(
        "recover_mark_for_invoice: recovered MARK=%s for invoice pk=%s "
        "uid=%s via RequestTransmittedDocs",
        matched.invoice_mark,
        invoice.pk,
        uid_to_find,
    )
    persist_recovered_mark(invoice, matched)
    return MarkLookup.FOUND
