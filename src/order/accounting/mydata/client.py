"""HTTP client for the AADE myDATA REST API.

Thin wrapper around :mod:`requests`. The retry policy is NOT in this
client — it's the caller's job (``order.accounting.mydata.service`` /
Celery task) to classify exceptions and retry, because retries need
to persist state (``mydata_status``, ``mydata_error_*``) between
attempts which the client shouldn't know about.

What this layer does handle:

- Timeouts (default 30s, configurable via ``MYDATA_REQUEST_TIMEOUT_SECONDS``).
- Header injection from :class:`MyDataConfig`.
- Exception taxonomy — turn ``requests`` failures into our typed
  :class:`MyDataError` subclasses so callers don't import ``requests``.
- Logging every request/response (redacted) so ops can debug
  without the Celery task dumping bodies.
"""

from __future__ import annotations

import logging
from datetime import date

import requests

from order.accounting.mydata.config import MyDataConfig
from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataTransportError,
)

logger = logging.getLogger(__name__)


class MyDataClient:
    """Stateful HTTP client bound to a :class:`MyDataConfig`.

    Construct fresh per task invocation (config snapshot may change
    between calls; sessions are cheap).
    """

    def __init__(self, config: MyDataConfig):
        self._config = config
        self._session = requests.Session()
        self._session.headers.update(config.headers())

    def send_invoices(self, xml_bytes: bytes) -> bytes:
        """POST the ``InvoicesDoc`` payload to ``/SendInvoices``.

        Returns the raw response XML bytes — caller parses via
        :func:`order.accounting.mydata.parser.parse_response_doc`.
        """
        return self._post("/SendInvoices", xml_bytes)

    def confirm_delivery_return(self, xml_bytes: bytes) -> bytes:
        """POST a ``ConfirmDeliveryReturnRequest`` to
        ``/ConfirmDeliveryReturn`` (DeliveryNote API v2.0.2, §3.2.7): the
        issuer declares that a movement ended with the goods back. Answers a
        ``ResponseDoc``, like ``SendInvoices``."""
        return self._post("/ConfirmDeliveryReturn", xml_bytes)

    def cancel_invoice(
        self, mark: int, entity_vat_number: str | None = None
    ) -> bytes:
        """POST ``/CancelInvoice?mark={mark}``. Body is empty — all
        params travel on the query string per AADE v1.0.10 §4.2.5."""
        params: dict[str, str] = {"mark": str(mark)}
        if entity_vat_number:
            params["entityVatNumber"] = entity_vat_number
        url = f"{self._config.base_url}/CancelInvoice"
        logger.info(
            "myDATA CancelInvoice mark=%s env=%s",
            mark,
            self._config.environment,
        )
        try:
            response = self._session.post(
                url,
                params=params,
                timeout=self._config.request_timeout_seconds,
            )
        except requests.RequestException as exc:
            logger.warning("myDATA CancelInvoice transport error: %s", exc)
            raise MyDataTransportError(str(exc)) from exc
        self._raise_for_status(response)
        return response.content

    def request_transmitted_docs(
        self,
        *,
        entity_vat_number: str,
        after_mark: int = 0,
        date_from: date | None = None,
        date_to: date | None = None,
        next_partition_key: str | None = None,
        next_row_key: str | None = None,
    ) -> bytes:
        """GET ``/RequestTransmittedDocs``: our documents, and the
        cancellations of them, whose MARK is greater than *after_mark*,
        optionally in an issue-date window.

        Per AADE myDATA API Documentation v1.0.10 (prod URL extracted
        from the PDF's hyperlinks):

            GET /RequestTransmittedDocs
                ?mark={mark}          — start-from MARK (0 = beginning)
                [&dateFrom]           — ISO date filter lower bound
                [&dateTo]             — ISO date filter upper bound
                [&entityVatNumber]    — issuer VAT (narrows to our docs)
                [&counterVatNumber]   — counterpart VAT (unused here)
                [&invType]            — invoice type filter (unused here)
                [&maxMark]            — upper MARK bound (unused here)
                [&nextPartitionKey]   — Azure Table Storage continuation
                [&nextRowKey]         — Azure Table Storage continuation

        We always supply ``entityVatNumber`` + ``dateFrom``/``dateTo`` to
        scope results as tightly as possible. We set ``mark=0`` to start
        from the beginning of the filtered window (AADE returns docs in
        ascending MARK order). If AADE returns continuation tokens we
        follow them until the result set is exhausted.

        NOTE: This endpoint returns ``RequestedDoc`` (NOT ``ResponseDoc``)
        wrapping ``invoicesDoc`` → ``invoice[]``. Each invoice carries
        ``invoiceMark`` + ``uid`` among other fields.

        ASSUMPTION (not confirmed against sandbox): the dev base URL
        for this endpoint does NOT include the ``/myDATA`` path prefix —
        per the second set of hyperlinks extracted from the PDF, the dev
        endpoint is ``https://mydataapidev.aade.gr/RequestTransmittedDocs``
        while the prod endpoint is
        ``https://mydatapi.aade.gr/myDATA/RequestTransmittedDocs``.
        The ``MyDataConfig.base_url`` already encodes this distinction,
        so we just prepend the method path.
        """
        params: dict[str, str] = {
            "mark": str(after_mark),
            "entityVatNumber": entity_vat_number,
        }
        if date_from is not None:
            params["dateFrom"] = date_from.strftime("%d/%m/%Y")
        if date_to is not None:
            params["dateTo"] = date_to.strftime("%d/%m/%Y")
        if next_partition_key:
            params["nextPartitionKey"] = next_partition_key
        if next_row_key:
            params["nextRowKey"] = next_row_key

        url = f"{self._config.base_url}/RequestTransmittedDocs"
        logger.info(
            "myDATA RequestTransmittedDocs entityVat=%s mark>%s dateFrom=%s "
            "dateTo=%s env=%s",
            entity_vat_number,
            after_mark,
            date_from,
            date_to,
            self._config.environment,
        )
        try:
            response = self._session.get(
                url,
                params=params,
                timeout=self._config.request_timeout_seconds,
            )
        except requests.RequestException as exc:
            logger.warning(
                "myDATA RequestTransmittedDocs transport error: %s", exc
            )
            raise MyDataTransportError(str(exc)) from exc
        self._raise_for_status(response)
        return response.content

    def _post(self, path: str, xml_bytes: bytes) -> bytes:
        url = f"{self._config.base_url}{path}"
        logger.info(
            "myDATA POST %s bytes=%d env=%s",
            path,
            len(xml_bytes),
            self._config.environment,
        )
        try:
            response = self._session.post(
                url,
                data=xml_bytes,
                timeout=self._config.request_timeout_seconds,
            )
        except requests.RequestException as exc:
            logger.warning("myDATA %s transport error: %s", path, exc)
            raise MyDataTransportError(str(exc)) from exc
        self._raise_for_status(response)
        return response.content

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        """Translate raw HTTP errors to our exception hierarchy.

        Row-level ``ValidationError`` codes come back inside a 200
        response body — the service layer decides those. Here we only
        classify transport-level failures.
        """
        # ``requests.Response.status_code`` is typed ``int | None`` but
        # at runtime is always populated once the request completes —
        # coerce early so narrowing works the rest of the function.
        status = response.status_code or 0
        if 200 <= status < 300:
            return
        body_preview = (response.text or "")[:500]
        if status in (401, 403):
            raise MyDataAuthError(
                f"AADE rejected credentials ({status}): {body_preview}",
                code=str(status),
            )
        if status == 429 or status >= 500:
            raise MyDataTransportError(
                f"AADE HTTP {status}: {body_preview}",
                code=str(status),
            )
        # 4xx other than auth / throttle → payload problem. Fall back
        # to a transport error so the caller retries once; the service
        # layer converts terminal row-level errors to ValidationError.
        raise MyDataTransportError(
            f"AADE HTTP {status}: {body_preview}",
            code=str(status),
        )
