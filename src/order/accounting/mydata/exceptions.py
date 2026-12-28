"""Typed exceptions for the myDATA integration.

The distinction between transport / auth / validation / duplicate
errors drives the retry policy in :func:`order.accounting.mydata.service.submit_document`
and the UI copy in the admin action — so every error path must land
on one of these classes.

=============================  =========================
Class                          Retryable?
=============================  =========================
MyDataTransportError           yes (network, 5xx, 429)
MyDataAuthError                no (rotate creds)
MyDataValidationError          no (fix master data)
MyDataDuplicateError           no (recover via query)
MyDataSendInFlight             no (the sweep, once it ended)
MyDataReceiptCanceling         no (the end of that cancel)
MyDataDocumentInForce          no (cancel that one first)
=============================  =========================
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


class MyDataError(Exception):
    """Base class for every error raised by the myDATA integration."""

    code: str = ""
    message: str = ""

    def __init__(self, message: str = "", *, code: str = ""):
        self.message = message or self.__class__.__name__
        self.code = code
        super().__init__(self.message)


class MyDataTransportError(MyDataError, ConnectionError):
    """Transient transport-level failure — network error, timeout,
    5xx, or 429 rate-limit. The Celery task retries these with
    exponential backoff using the same ``uid`` (AADE dedupes).

    A ``ConnectionError``: AADE could not be reached or answered, so a
    task's ``autoretry_for`` names it through ``core.retry``'s transient
    network set, like any other service that did not answer."""


class MyDataNotListedError(MyDataTransportError):
    """AADE answered ``RequestTransmittedDocs`` and does not list the
    document: nothing about it can be concluded from the listing. Still a
    transport error to every caller that only retries; the settle of a
    canceled order's receipt tells it apart after a 301 to its cancel
    (``order.tasks.settle_canceled_receipt``)."""


class MyDataSendInFlight(MyDataError):
    """A send of the document may still be running (no answer on record,
    before its deadline, ``movement.send_in_flight``), so nothing is sent
    over it. Not retried by the task: retries would end inside the
    deadline. ``order.tasks.retry_receipts_with_mydata`` takes the document
    up once the deadline passed and no answer came."""


class MyDataReceiptCanceling(MyDataError):
    """The receipt that the document names is canceled, or a cancel of it is
    open, so the document is not sent. Not retried by the task: what waited goes
    on when that cancel ends (``order.tasks.credit_receipts.go_on_with``)."""


class MyDataDocumentInForce(MyDataError):
    """A receipt is not canceled while AADE holds, or may hold, *documents*
    that name it (``order.accounting.open_cancel.in_force_of``)."""

    def __init__(self, documents: Sequence[Any]):
        self.documents = documents
        super().__init__(
            "In force: " + ", ".join(each.document_number for each in documents)
        )


class MyDataAuthError(MyDataError):
    """Authentication / authorization failure — ``aade-user-id`` or
    ``Ocp-Apim-Subscription-Key`` rejected, or subscription not
    approved. Retrying will not help; rotate credentials."""


class MyDataValidationError(MyDataError):
    """Terminal schema / data validation error from AADE. Invoice is
    marked ``REJECTED``; operator must correct master data (seller VAT,
    VAT category, rounding, etc.) and regenerate."""


class MyDataDuplicateError(MyDataError):
    """AADE error ``228`` — the ``uid`` was already registered under
    another MARK. The integration recovers by querying
    ``RequestTransmittedDocs`` and writing the existing MARK back to
    the invoice — it is not a user-facing error."""
