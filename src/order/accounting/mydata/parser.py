"""Parse AADE ``ResponseDoc`` XML into typed Python structures.

Per AADE v1.0.10 §6.1, every submission endpoint (``SendInvoices``,
``CancelInvoice``, classification endpoints) returns a ``ResponseDoc``
containing one ``<response>`` per submitted entity. Each row carries
``statusCode`` plus either MARK fields (on success) or ``errors``
(on failure) — and the whole thing can be partially successful
(some rows succeed, some don't), which :func:`parse_response_doc`
surfaces via per-row ``status``.

Status codes per the spec: ``Success``, ``ValidationError``,
``TechnicalError``, ``XMLSyntaxError``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal, cast, get_args
from xml.etree.ElementTree import Element, ParseError

# AADE's answers come over the network, and a response wraps a second XML
# document in an element's text; defusedxml refuses entity declarations
# and external references in both, as for every other untrusted XML here.
from defusedxml.ElementTree import fromstring

from order.accounting.mydata.exceptions import MyDataTransportError
from order.accounting.mydata.types import ERROR_DUPLICATE_UID

StatusCode = Literal[
    "Success", "ValidationError", "TechnicalError", "XMLSyntaxError"
]

# Runtime whitelist for narrowing arbitrary strings back to the
# Literal. ``get_args(StatusCode)`` keeps this in sync automatically.
_STATUS_CODES: frozenset[str] = frozenset(get_args(StatusCode))


def _coerce_status(raw: str | None) -> StatusCode:
    """Narrow AADE's ``statusCode`` string to our ``StatusCode`` Literal.

    AADE always returns one of the four values, but a malformed /
    partial response could theoretically carry something else — treat
    unknowns as ``TechnicalError`` so the caller reacts conservatively.
    """
    if raw and raw in _STATUS_CODES:
        return cast(StatusCode, raw)
    return "TechnicalError"


@dataclass(frozen=True)
class MyDataError:
    """One ``ErrorType`` row inside a non-success response."""

    code: str
    message: str


@dataclass(frozen=True)
class ResponseRow:
    """One ``<response>`` element in the ``ResponseDoc``.

    At most one of ``invoice_mark`` / ``cancellation_mark`` /
    ``classification_mark`` / ``delivery_return_mark`` is populated, reflecting the submission
    kind. ``qr_url`` is populated only on successful invoice rows
    of types 1.1–11.5 (per AADE v1.0.10 §6.1 note 9).
    """

    index: int
    status_code: StatusCode
    invoice_uid: str = ""
    invoice_mark: int | None = None
    cancellation_mark: int | None = None
    classification_mark: int | None = None
    delivery_return_mark: int | None = None
    authentication_code: str = ""
    qr_url: str = ""
    errors: list[MyDataError] = field(default_factory=list)

    @property
    def is_success(self) -> bool:
        return self.status_code == "Success"

    @property
    def refusal(self) -> tuple[str, str]:
        """The code and message of an answer that is no success: the first
        error's code, and the message of every one, so whoever corrects the
        document sees them all at once. Every error after the first keeps its
        code before its message, and one AADE repeats (once per line) is told
        once. The status when AADE gave no error.

        Error 228 counts as the first wherever it stands: AADE holds the
        document, so whatever else it says of it, it is never corrected and
        sent anew."""
        if not self.errors:
            return "", self.status_code
        first, *others = sorted(
            dict.fromkeys(self.errors),
            key=lambda error: error.code != ERROR_DUPLICATE_UID,
        )
        return first.code, "; ".join(
            [first.message, *(f"{e.code} {e.message}" for e in others)]
        )


@dataclass(frozen=True)
class ResponseDoc:
    """Parsed ``ResponseDoc`` — a list of :class:`ResponseRow`."""

    rows: list[ResponseRow]

    def first(self) -> ResponseRow:
        """Convenience for single-entity submissions. Synthesises a
        ``TechnicalError`` row with no mark when the response doc is
        empty — happens for some AADE gateway faults (auth issues
        that land as 200 with an empty body). Callers branch on
        ``status_code`` anyway, so this keeps the downstream
        classification logic consistent instead of crashing with
        ``IndexError``."""
        if not self.rows:
            return ResponseRow(
                index=0,
                status_code="TechnicalError",
                errors=[
                    MyDataError(
                        code="",
                        message="AADE returned an empty ResponseDoc",
                    )
                ],
            )
        return self.rows[0]


def _document_root(xml_bytes: bytes) -> Element:
    """The root of an answer of AADE's, unwrapped from the DataContract
    ``<string>`` envelope its dev endpoint sometimes adds (the inner XML,
    entity-escaped as text; ElementTree resolves the entities on parse).

    An answer that is not XML at all (an empty or cut-off body behind an
    HTTP 200, a gateway's HTML page) says nothing of what became of the
    request: it raises ``MyDataTransportError``, like an answer that never
    came, so the caller records the send as unanswered and retries it
    instead of failing with a ``ParseError`` that no handler expects."""
    try:
        root = fromstring(xml_bytes)
        if _local(root.tag) == "string" and root.text:
            root = fromstring(root.text.encode("utf-8"))
    except ParseError as exc:
        raise MyDataTransportError(
            f"AADE answered with no readable document: {exc}"
        ) from exc
    return root


def parse_response_doc(xml_bytes: bytes) -> ResponseDoc:
    """Parse the ``ResponseDoc`` XML returned by any AADE submission.

    Shape tolerance: AADE's dev endpoint sometimes wraps the real
    ``ResponseDoc`` inside a Microsoft DataContract ``<string>``
    envelope (``xmlns="http://schemas.microsoft.com/2003/10/Serialization/"``)
    with the inner XML HTML-entity-escaped as text. We unwrap that
    form before parsing. The bare and namespaced ``ResponseDoc``
    forms both work via the namespace-stripping in ``_local``.
    """
    root = _document_root(xml_bytes)
    rows = [_parse_row(el) for el in _iter_children(root, "response")]
    return ResponseDoc(rows=rows)


def _parse_row(el: Element) -> ResponseRow:
    status_code = _coerce_status(_text(el, "statusCode"))
    index = int(_text(el, "index") or "0")
    # AADE wraps multiple ``<error>`` rows inside a single
    # ``<errors>`` container (per v1.0.10 §6.1 ErrorType list). Flat
    # test fixtures sometimes inline the ``<code>`` / ``<message>``
    # directly in ``<errors>`` — tolerate both shapes.
    errors: list[MyDataError] = []
    for errors_el in _iter_children(el, "errors"):
        inner_errors = list(_iter_children(errors_el, "error"))
        if inner_errors:
            for err_el in inner_errors:
                errors.append(
                    MyDataError(
                        code=_text(err_el, "code") or "",
                        message=_text(err_el, "message") or "",
                    )
                )
        else:
            # Legacy / flat shape: <errors><code/><message/></errors>
            errors.append(
                MyDataError(
                    code=_text(errors_el, "code") or "",
                    message=_text(errors_el, "message") or "",
                )
            )
    return ResponseRow(
        index=index,
        status_code=status_code,
        invoice_uid=_text(el, "invoiceUid") or "",
        invoice_mark=_int_or_none(_text(el, "invoiceMark")),
        cancellation_mark=_int_or_none(_text(el, "cancellationMark")),
        classification_mark=_int_or_none(_text(el, "classificationMark")),
        delivery_return_mark=_int_or_none(_text(el, "deliveryReturnMark")),
        authentication_code=_text(el, "authenticationCode") or "",
        qr_url=_text(el, "qrUrl") or "",
        errors=errors,
    )


def _iter_children(el: Element, local_name: str):
    for child in el:
        if _local(child.tag) == local_name:
            yield child


def _text(el: Element, local_name: str) -> str | None:
    for child in el:
        if _local(child.tag) == local_name:
            return (child.text or "").strip() or None
    return None


def _local(tag: str) -> str:
    """Strip the XML namespace prefix from a tag name."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


@dataclass(frozen=True)
class TransmittedDoc:
    """One ``<invoice>`` element inside a ``RequestedDoc`` response.

    AADE's ``RequestTransmittedDocs`` returns a ``RequestedDoc`` whose
    ``<invoicesDoc>`` wraps ``<invoice>`` children (``AadeBookInvoiceType``).
    Each invoice carries ``<uid>`` (the submitter-generated SHA-1 we sent)
    and ``<mark>`` (the AADE-assigned Registration Number), which MARK
    recovery matches on, and what recovery keeps of the registered
    document: its ``<qrCodeUrl>`` and its header's ``<dispatchDate>``. The
    rest of the invoice (issuer, lines, totals) is present but ignored.

    Element names validated against the AADE myDATA invoice schema
    (``AadeBookInvoiceType``: ``uid`` + ``mark`` as direct children of
    ``<invoice>``) and the reference ``firebed/aade-mydata`` library.
    """

    uid: str
    invoice_mark: int | None
    #: ``cancelledByMark``: the MARK of the cancellation of this
    #: document, filled by AADE (``AadeBookInvoiceType``, v2.0.2).
    cancelled_by_mark: int | None = None
    #: ``qrCodeUrl``: AADE's verification URL of the document, the
    #: listing's name for what a ``SendInvoices`` answer calls ``qrUrl``;
    #: empty when AADE lists none.
    qr_code_url: str = ""
    #: ``invoiceHeader/dispatchDate``: the movement's start as AADE
    #: registered it, ``None`` for a document without movement.
    dispatch_date: date | None = None


@dataclass(frozen=True)
class RequestedDocResult:
    """Parsed ``RequestedDoc`` response from ``RequestTransmittedDocs``.

    ``docs`` is the flat list of all ``<invoice>`` elements found across
    all ``<invoicesDoc>`` groups. ``next_partition_key`` and
    ``next_row_key`` are the Azure Table Storage continuation tokens;
    both are ``None`` when the result set is exhausted (i.e. no more
    pages to fetch).
    """

    docs: list[TransmittedDoc]
    next_partition_key: str | None = None
    next_row_key: str | None = None
    #: ``cancelledInvoicesDoc``: the MARK of each cancelled document
    #: mapped to the MARK of its cancellation (``CancelledInvoiceType``:
    #: ``invoiceMark``, ``cancellationMark``).
    cancellations: dict[int, int] = field(default_factory=dict)


def parse_requested_doc(xml_bytes: bytes) -> RequestedDocResult:
    """Parse the ``RequestedDoc`` XML returned by ``RequestTransmittedDocs``.

    Validated structure (AADE myDATA invoice schema; confirmed against the
    official RequestTransmittedDocs endpoint docs and the reference
    ``firebed/aade-mydata`` library, incl. its sample response):

        <RequestedDoc xmlns="http://www.aade.gr/myDATA/invoice/v1.0">
          <continuationToken>            <!-- present only when paged -->
            <nextPartitionKey>...</nextPartitionKey>
            <nextRowKey>...</nextRowKey>
          </continuationToken>
          <invoicesDoc>
            <invoice>
              <uid>...</uid>
              <mark>...</mark>
              ...
            </invoice>
            ...
          </invoicesDoc>
        </RequestedDoc>

    When no documents match the query, ``invoicesDoc`` may be absent or
    empty — we return an empty ``docs`` list. The ``continuationToken`` is
    absent on the final (or only) page, leaving both keys ``None``.
    Namespaces are stripped via ``_local`` so the default ``xmlns`` AADE
    sets does not affect element matching.
    """
    root = _document_root(xml_bytes)
    if _local(root.tag) != "RequestedDoc":
        # An XML answer that is not AADE's (a gateway's page, an error
        # envelope) lists nothing, which must not read as "AADE holds no
        # such document" (``types.MarkLookup.ABSENT``).
        raise MyDataTransportError(
            f"AADE answered with a {_local(root.tag)!r} document, not a "
            "RequestedDoc."
        )

    docs: list[TransmittedDoc] = []
    for invoices_doc_el in _iter_children(root, "invoicesDoc"):
        for invoice_el in _iter_children(invoices_doc_el, "invoice"):
            docs.append(
                TransmittedDoc(
                    uid=_text(invoice_el, "uid") or "",
                    invoice_mark=_int_or_none(_text(invoice_el, "mark")),
                    cancelled_by_mark=_int_or_none(
                        _text(invoice_el, "cancelledByMark")
                    ),
                    qr_code_url=_text(invoice_el, "qrCodeUrl") or "",
                    dispatch_date=_dispatch_date(invoice_el),
                )
            )

    cancellations: dict[int, int] = {}
    for cancelled_doc_el in _iter_children(root, "cancelledInvoicesDoc"):
        for cancelled_el in _iter_children(
            cancelled_doc_el, "cancelledInvoice"
        ):
            invoice_mark = _int_or_none(_text(cancelled_el, "invoiceMark"))
            cancellation_mark = _int_or_none(
                _text(cancelled_el, "cancellationMark")
            )
            if invoice_mark is not None and cancellation_mark is not None:
                cancellations[invoice_mark] = cancellation_mark

    # nextPartitionKey / nextRowKey live INSIDE the <continuationToken>
    # wrapper, not as direct children of <RequestedDoc>.
    next_partition_key: str | None = None
    next_row_key: str | None = None
    for ct_el in _iter_children(root, "continuationToken"):
        next_partition_key = _text(ct_el, "nextPartitionKey")
        next_row_key = _text(ct_el, "nextRowKey")
        break

    return RequestedDocResult(
        docs=docs,
        next_partition_key=next_partition_key,
        next_row_key=next_row_key,
        cancellations=cancellations,
    )


def _dispatch_date(invoice_el: Element) -> date | None:
    """The ``dispatchDate`` of an ``<invoice>``'s header, or ``None`` when
    it has none or AADE's value is not an ``xs:date``."""
    for header_el in _iter_children(invoice_el, "invoiceHeader"):
        value = _text(header_el, "dispatchDate")
        if not value:
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _int_or_none(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None
