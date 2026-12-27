"""HTTP client for the ACS REST API (single endpoint, RPC-style).

The full API is documented in ACS's manual, "ACS Rest API"
(https://www.acscourier.net/media/syoaswsf/acs-web-services.pdf);
"the manual" and "the PDF" in this app mean that document.  Every
call is a ``POST`` to the same URL with body
``{"ACSAlias": "<MethodName>", "ACSInputParameters": {...}}`` and a
single static ``AcsApiKey`` header.  The wire envelope mis-spells
``ACSOutputResponce`` (sic) — we keep the spelling on the wire layer
and expose typed methods with normal names.

Pagination, OAuth tokens and webhooks do not exist; tracking is
poll-based via ``ACS_Trackingsummary`` / ``ACS_TrackingDetails``.
"""

from __future__ import annotations

import base64
import logging
import time
from typing import Any

import requests
from django.conf import settings
from urllib3.exceptions import MaxRetryError, NewConnectionError

from shipping.carrier_http import CARRIER_RETRY, carrier_session
from shipping_acs import voucher_hold
from shipping_acs.concurrency import acs_request_slot
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsAuthError,
    AcsConfigError,
    AcsOutcomeUnknownError,
    AcsRetryableError,
    AcsUndocumentedHttpError,
    AcsVoucherRequestHeldError,
    AcsVoucherRequestNotSentError,
)
from shipping_acs.observability import Exchange, observe_call
from tenant import credentials as tenant_credentials

logger = logging.getLogger("shipping_acs.client")

# The two read-only aliases of the tracking poll. They write nothing at
# ACS, which is why the retention sweep keeps their successful calls for
# a shorter period than the rest (``ACS_API_CALL_POLL_RETENTION_DAYS``).
TRACKING_SUMMARY_ALIAS = "ACS_Trackingsummary"
TRACKING_DETAILS_ALIAS = "ACS_TrackingDetails"
TRACKING_ALIASES = (TRACKING_SUMMARY_ALIAS, TRACKING_DETAILS_ALIAS)

# What ACS's web service says in its own envelope when it could not reach the
# system behind it ("ACS:Error Creating Client Connection", to a station sync,
# 27 December 2026). It passes, and it is no answer to what was asked.
ACS_UNREACHABLE_BEHIND = "error creating client connection"

# Every ACS call is a POST, so under the carriers' one retry rule
# (``shipping.carrier_http.CARRIER_RETRY``) only a request that never
# connected is sent again: no request was ever delivered, so no risk of
# duplicate mutation on the ACS side. 5xx and read-timeout responses are
# NOT sent again because write aliases like ``ACS_Create_Voucher`` are
# not idempotent — a second voucher request for one order has minted a
# second voucher in stage (order 682, 2026-04-29). The caller decides:
# ``_exchange`` raises ``AcsOutcomeUnknownError`` for every failure
# after the request may have left, and
# ``AcsVoucherMinting.create_voucher_for_order`` records such a voucher
# request as one of unknown outcome that nothing sends again.


def worst_case_request_seconds(timeout: float) -> float:
    """Longest one ``_call`` can hold the connection to ACS.

    ``requests`` applies ``timeout`` to the connect and to each read
    separately, and ``CARRIER_RETRY`` re-attempts a failed connect
    ``min(total, connect)`` times (``total`` when ``connect`` is unset)
    with urllib3's backoff in between (none before the first retry,
    ``factor * 2 ** (n - 1)`` capped at ``backoff_max`` after the n-th
    error). Every attempt can spend the
    whole connect timeout, then the one read that gets an answer can spend
    the read timeout. The slot lease in ``shipping_acs.concurrency`` is
    this figure, so it outlives any request by construction. DNS
    resolution is outside ``timeout`` and a body trickled slower than one
    chunk per ``timeout`` is not bounded by it; the holder-token release
    keeps an expired lease harmless to the next holder either way.
    """
    total = CARRIER_RETRY.total or 0
    connect = CARRIER_RETRY.connect
    retries = total if connect is None else min(total, connect)
    backoff = sum(
        min(
            CARRIER_RETRY.backoff_max,
            CARRIER_RETRY.backoff_factor * 2 ** (errors - 1),
        )
        for errors in range(2, retries + 1)
    )
    return (retries + 1) * timeout + backoff + timeout


def _never_connected(
    exc: requests.ConnectionError | requests.Timeout,
) -> bool:
    """Whether the request failed before a connection to ACS existed.

    ``requests`` raises ``ConnectTimeout`` when every connect attempt
    timed out, and a ``ConnectionError`` wrapping urllib3's
    ``MaxRetryError`` whose reason is a ``NewConnectionError`` (a refused
    connection or a failed DNS lookup, ``NameResolutionError``) when
    every attempt failed to connect (``requests/adapters.py``,
    ``HTTPAdapter.send``). Those are the only failures in which no byte
    of the request reached ACS; urllib3 itself retries only them
    (``Retry._is_connection_error``).
    """
    if isinstance(exc, requests.ConnectTimeout):
        return True
    wrapped = exc.args[0] if exc.args else None
    return isinstance(wrapped, MaxRetryError) and isinstance(
        wrapped.reason, NewConnectionError
    )


class AcsClient:
    """Thin RPC wrapper around the ACS REST API.

    One instance per consumer — do not instantiate at import time;
    instantiate inside the call site so missing credentials are
    surfaced via :class:`AcsConfigError` only when the client is
    actually used.

    Credentials default to the active tenant's ``Tenant.acs_*`` fields
    (via ``tenant.credentials.acs_credentials()`` — no platform-wide
    fallback) and can be overridden in tests via constructor kwargs.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        company_id: str | None = None,
        company_password: str | None = None,
        user_id: str | None = None,
        user_password: str | None = None,
        billing_code: str | None = None,
        api_base_url: str | None = None,
        timeout: int | None = None,
        session: requests.Session | None = None,
    ) -> None:
        creds = tenant_credentials.acs_credentials()
        self.api_key = api_key or creds["api_key"]
        self.company_id = company_id or creds["company_id"]
        self.company_password = company_password or creds["company_password"]
        self.user_id = user_id or creds["user_id"]
        self.user_password = user_password or creds["user_password"]
        self.billing_code = billing_code or creds["billing_code"]
        self.api_base_url = (
            api_base_url
            or getattr(
                settings,
                "ACS_API_BASE_URL",
                "https://webservices.acscourier.net/ACSRestServices/api/ACSAutoRest",
            )
        ).rstrip("/")
        self.timeout = timeout or getattr(settings, "ACS_HTTP_TIMEOUT", 15)

        missing = [
            name
            for name, value in [
                ("acs_api_key", self.api_key),
                ("acs_company_id", self.company_id),
                ("acs_company_password", self.company_password),
                ("acs_user_id", self.user_id),
                ("acs_user_password", self.user_password),
            ]
            if not value
        ]
        if missing:
            raise AcsConfigError(
                f"Missing required Tenant ACS fields: {', '.join(missing)}"
            )

        self._session = session if session is not None else carrier_session()

    # ------------------------------------------------------------------
    # Internal call helper
    # ------------------------------------------------------------------

    def _creds(self) -> dict[str, Any]:
        """Return the per-request credential block injected into every body."""
        return {
            "Company_ID": self.company_id,
            "Company_Password": self.company_password,
            "User_ID": self.user_id,
            "User_Password": self.user_password,
        }

    def _call(
        self,
        alias: str,
        params: dict[str, Any] | None = None,
        *,
        background: bool = False,
        request_id: str = "",
    ) -> dict[str, Any]:
        """Perform an ACS RPC call and record what happened.

        ``background`` marks the calls no shopper waits for (the tracking
        polls, the nightly stations download), which may not take the
        slots reserved for interactive calls (``acs_request_slot``).
        ``request_id`` is given for a voucher request only: its identity
        for the store's voucher hold (``_admit_voucher_request``).

        Returns the unwrapped ``ACSOutputResponce`` payload (note the
        misspelling — keep it on the wire side).  Raises typed
        exceptions on transport or business errors.

        Every alias passes through here, so this is the one place a call
        is logged and written to ``AcsApiCall`` (see
        ``shipping_acs.observability``); observing never alters the
        result or the exception. A voucher request the store's voucher
        hold stopped at the slot was not sent, so it is not a call and
        leaves neither: the history of an outage must not show failed
        creates that never left.
        """
        started = time.monotonic()
        exchange = Exchange()
        try:
            envelope = self._exchange(
                alias, params, background, exchange, request_id
            )
        except AcsVoucherRequestNotSentError:
            raise
        except Exception as exc:
            observe_call(
                alias=alias,
                params=params,
                started=started,
                exchange=exchange,
                exc=exc,
            )
            raise
        observe_call(
            alias=alias, params=params, started=started, exchange=exchange
        )
        return envelope

    def _exchange(
        self,
        alias: str,
        params: dict[str, Any] | None,
        background: bool,
        exchange: Exchange,
        request_id: str,
    ) -> dict[str, Any]:
        """The wire exchange; ``exchange`` collects status and body."""
        body = {
            "ACSAlias": alias,
            "ACSInputParameters": {**self._creds(), **(params or {})},
        }

        lease_seconds = worst_case_request_seconds(self.timeout)
        try:
            # Every ACS call, whatever the alias, takes a slot: ACS
            # rejects overlapping calls from one account with a 406.
            with acs_request_slot(
                account=self.company_id,
                alias=alias,
                lease_seconds=lease_seconds,
                background=background,
            ):
                if alias == voucher_hold.HELD_ALIAS:
                    self._admit_voucher_request(lease_seconds, request_id)
                response = self._session.post(
                    self.api_base_url,
                    json=body,
                    headers={
                        "AcsApiKey": self.api_key,
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    timeout=self.timeout,
                )
        except (requests.ConnectionError, requests.Timeout) as exc:
            # Only a connection that was never established proves the
            # request never reached ACS. Everything else (a read timeout,
            # a connection dropped after the body left, which requests
            # re-raises from urllib3's ProtocolError as a plain
            # ConnectionError) may have been executed, so it is an
            # unknown outcome: ``create_voucher_for_order`` never sends
            # such a voucher request again.
            error = (
                AcsRetryableError
                if _never_connected(exc)
                else AcsOutcomeUnknownError
            )
            raise error(
                alias=alias,
                error_message=(
                    f"ACS timeout after {self.timeout}s: {exc}"
                    if isinstance(exc, requests.Timeout)
                    else f"ACS connection error: {exc}"
                ),
            ) from exc

        exchange.http_status = response.status_code
        if response.status_code >= 400:
            exchange.body = response.text[:500]

        # Auth failures bypass the JSON envelope. ACS answers 406 to
        # overlapping calls from one account, which ``acs_request_slot``
        # now bounds; a rejection that still gets through was never
        # processed, so AcsAuthError is retryable — see its docstring.
        # Only a *persistent* rejection indicates a bad key or a
        # de-listed IP.
        if response.status_code in (403, 406):
            raise AcsAuthError(
                alias=alias,
                error_message=(
                    "ACS rejected the request at the auth layer "
                    "(usually too many calls in flight at once, which "
                    "succeeds on retry; persistent failures mean an invalid "
                    "AcsApiKey or a calling IP missing from the "
                    "allow-list)."
                ),
                http_status=response.status_code,
            )

        if response.status_code >= 500:
            # The manual documents 200, 403 and 406 only (p. 1-2), so a
            # 5xx, whoever sent it, says nothing about whether ACS
            # executed the call.
            logger.warning(
                "ACS %s → HTTP %s: %s",
                alias,
                response.status_code,
                response.text[:500],
            )
            raise AcsOutcomeUnknownError(
                alias=alias,
                error_message=f"ACS server error {response.status_code}",
                http_status=response.status_code,
            )

        if response.status_code >= 400:
            raise AcsUndocumentedHttpError(
                alias=alias,
                error_message=response.text[:500] or "ACS HTTP error",
                http_status=response.status_code,
            )

        try:
            payload = response.json() or {}
        except ValueError as exc:
            # ACS answered, so it executed the call; what it did is
            # unreadable.
            raise AcsOutcomeUnknownError(
                alias=alias,
                error_message=f"ACS returned non-JSON body: {exc}",
                http_status=response.status_code,
            ) from exc

        exchange.body = payload

        if payload.get("ACSExecution_HasError"):
            error_message = payload.get("ACSExecutionErrorMessage") or (
                "ACS reported an unspecified error."
            )
            # Not a refusal, and the manual does not say how far the call
            # got: a read is repeated, a voucher request is not.
            error = (
                AcsOutcomeUnknownError
                if ACS_UNREACHABLE_BEHIND in error_message.casefold()
                else AcsAPIError
            )
            raise error(
                alias=alias,
                error_message=error_message,
                http_status=response.status_code,
                raw=payload,
            )

        # The wire envelope mis-spells ACSOutputResponce; we accept both
        # spellings defensively in case ACS ever fixes it.
        return (
            payload.get("ACSOutputResponce")
            or payload.get("ACSOutputResponse")
            or {}
        )

    @staticmethod
    def _admit_voucher_request(lease_seconds: float, request_id: str) -> None:
        """Ask the store's voucher hold whether this request may be sent.

        Asked inside the slot, as the last thing before the POST: a
        request that waited for its slot behind one that failed is then
        held, so a failing ACS costs the requests in flight and not the
        ones queued behind them. ``request_id`` is the request's
        identity (``AcsMintClaims._request_id``): the one let through first
        takes the turn under it, and only its outcome settles the turn.
        Nothing was sent when this raises, and that includes a hold that
        could not be read: it must never look like a request of unknown
        outcome.
        """
        try:
            voucher_hold.admit(
                lease_seconds=lease_seconds, request_id=request_id
            )
        except AcsVoucherRequestHeldError:
            raise
        except Exception as exc:
            raise AcsVoucherRequestNotSentError(
                alias=voucher_hold.HELD_ALIAS,
                error_message=(
                    f"Not sent: the ACS voucher hold could not be read: {exc}"
                ),
            ) from exc

    # ------------------------------------------------------------------
    # Helpers for unwrapping common response shapes
    # ------------------------------------------------------------------

    @staticmethod
    def _value_output(envelope: dict[str, Any]) -> dict[str, Any]:
        """Return the first ACSValueOutput row, or {} when missing."""
        rows = envelope.get("ACSValueOutput") or []
        return rows[0] if rows else {}

    @staticmethod
    def _table_output(envelope: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the ACSTableOutput.Table_Data rows, or [] when missing."""
        return (envelope.get("ACSTableOutput") or {}).get("Table_Data") or []

    # ------------------------------------------------------------------
    # Voucher creation / management
    # ------------------------------------------------------------------

    def create_voucher(
        self, params: dict[str, Any], *, request_id: str
    ) -> dict[str, Any]:
        """Call ``ACS_Create_Voucher``.

        ``params`` must include billing_code, recipient address fields,
        weight, item_quantity, charge_type, and optionally
        ``Acs_Station_Destination`` / ``Acs_Station_Branch_Destination``
        for Smartpoint pickups.

        ``request_id`` names this request to the store's voucher hold
        (``shipping_acs.voucher_hold.admit``).

        Returns the first ``ACSValueOutput`` row, which on success
        contains ``Voucher_No`` (and ``Voucher_No_Return`` when
        ``With_Return_Voucher`` was requested).
        """
        envelope = self._call(
            voucher_hold.HELD_ALIAS, params, request_id=request_id
        )
        return self._value_output(envelope)

    def get_multipart_vouchers(self, main_voucher_no: str) -> list[str]:
        """Return per-item child voucher numbers for ``main_voucher_no``.

        Used when ``Item_Quantity > 1``: ACS only mints child vouchers
        the first time you call this method (per PDF section "ΠΟΛΛΑΠΛΑ
        VOUCHERS").
        """
        envelope = self._call(
            "ACS_Get_Multipart_Vouchers",
            {"Main_Voucher_No": main_voucher_no},
        )
        rows = self._table_output(envelope)
        return [
            row["MultiPart_Voucher_No"]
            for row in rows
            if row.get("MultiPart_Voucher_No")
        ]

    def delete_voucher(self, voucher_no: str) -> None:
        """Cancel a voucher via ``ACS_Delete_Voucher``.

        Per PDF: only valid before the voucher is included in a pickup
        list.  Caller (``AcsVoucherRepairs.cancel_voucher``) enforces this.
        """
        self._call("ACS_Delete_Voucher", {"Voucher_No": voucher_no})

    def print_voucher(
        self,
        voucher_no: str,
        *,
        print_type: int = 2,
        start_position: int = 1,
    ) -> bytes:
        """Return the voucher label PDF bytes via ``ACS_Print_Voucher``.

        Per PDF: response is a base64-encoded PDF in
        ``ACSObjectOutput`` keyed by voucher_no.  print_type=2 → laser
        layout (4 vouchers per A4); print_type=1 → roll printer
        (single voucher).
        """
        envelope = self._call(
            "ACS_Print_Voucher",
            {
                "Voucher_No": voucher_no,
                "Print_Type": print_type,
                "Start_Position": start_position,
            },
        )
        return _decode_pdf(envelope, key=voucher_no, alias="ACS_Print_Voucher")

    # ------------------------------------------------------------------
    # Pickup list (daily manifest)
    # ------------------------------------------------------------------

    def issue_pickup_list(self, *, pickup_date: str) -> dict[str, Any]:
        """Finalise the day's vouchers and return the pickup list info.

        ``pickup_date`` must be ``YYYY-MM-DD``.  Returns the first
        ``ACSValueOutput`` row containing ``PickupList_No`` (or an
        ``Error_Message`` when no vouchers are eligible), plus an
        ``Unprinted_Vouchers`` list lifted out of ``ACSTableOutput``.

        That list is the whole point of the rejection response: the
        manual (the module docstring has its URL) documents a refusal as
        ``PickupList_No: null`` + ``Unprinted_Found: N`` in the value
        row, with the offending voucher numbers ONLY in the table
        rows. Returning the value row alone threw away the one field
        that says which vouchers to go and print.
        """
        envelope = self._call(
            "ACS_Issue_Pickup_List",
            {"Pickup_Date": pickup_date, "MyData": None},
        )
        unprinted = [
            str(row.get("Unprinted_Vouchers")).strip()
            for row in self._table_output(envelope)
            if str(row.get("Unprinted_Vouchers") or "").strip()
        ]
        return {**self._value_output(envelope), "Unprinted_Vouchers": unprinted}

    def print_pickup_list(
        self,
        *,
        mass_number: str,
        pickup_date: str,
    ) -> bytes:
        """Return the manifest PDF bytes via ``ACS_Print_Pickup_List``."""
        envelope = self._call(
            "ACS_Print_Pickup_List",
            {"Mass_Number": mass_number, "Pickup_Date": pickup_date},
        )
        return _decode_pdf(
            envelope, key=mass_number, alias="ACS_Print_Pickup_List"
        )

    def get_pickup_lists(self, *, pickup_date: str) -> list[dict[str, Any]]:
        """List all pickup lists for ``pickup_date`` (YYYY-MM-DD)."""
        envelope = self._call(
            "ACS_Get_Pickup_Lists", {"Pickup_Date": pickup_date}
        )
        return self._table_output(envelope)

    def get_pickup_list_vouchers(
        self, *, pickup_list_no: str, pickup_date: str
    ) -> list[str]:
        """Return the voucher numbers carried by ``pickup_list_no``.

        ``ACS_Pickup_List_Display_Voucher`` is the only way to learn
        which vouchers a manifest actually covers. Needed to reconcile a
        list ACS created but did not echo back from
        ``ACS_Issue_Pickup_List`` — see
        ``AcsPickupLists._adopt_pickup_lists_from_acs``.
        """
        envelope = self._call(
            "ACS_Pickup_List_Display_Voucher",
            {"PickupList_No": pickup_list_no, "Pickup_Date": pickup_date},
        )
        return [
            str(row.get("Voucher_no")).strip()
            for row in self._table_output(envelope)
            if str(row.get("Voucher_no") or "").strip()
        ]

    # ------------------------------------------------------------------
    # Tracking
    # ------------------------------------------------------------------

    def tracking_summary(self, voucher_no: str) -> dict[str, Any]:
        """Return the latest snapshot for ``voucher_no``.

        Maps to the first ``Table_Data`` row of ``ACS_Trackingsummary``,
        or {} when the voucher is unknown.
        """
        envelope = self._call(
            TRACKING_SUMMARY_ALIAS,
            {"Voucher_No": voucher_no},
            background=True,
        )
        rows = self._table_output(envelope)
        return rows[0] if rows else {}

    def tracking_details(self, voucher_no: str) -> list[dict[str, Any]]:
        """Return the full event history for ``voucher_no``."""
        envelope = self._call(
            TRACKING_DETAILS_ALIAS,
            {"Voucher_No": voucher_no},
            background=True,
        )
        return self._table_output(envelope)

    def pod_from_reference_no(self, reference_no: str) -> bytes:
        """Return proof-of-delivery PDF for a partner reference key."""
        envelope = self._call(
            "ACS_POD_FROM_REFERENCE_NO",
            {"reference_no": reference_no, "User_locals": "GR"},
        )
        return _decode_pdf(
            envelope, key=reference_no, alias="ACS_POD_FROM_REFERENCE_NO"
        )

    # ------------------------------------------------------------------
    # Stations / address tools
    # ------------------------------------------------------------------

    def stations(
        self,
        *,
        country: str = "GR",
        shop_kind: int | None = None,
        language: str = "GR",
    ) -> list[dict[str, Any]]:
        """Return ACS shops + Smartpoints, optionally filtered by kind."""
        params: dict[str, Any] = {
            "ACS_SHOP_COUNTRY_ID": country,
            "language": language,
        }
        if shop_kind is not None:
            params["ACS_SHOP_KIND"] = shop_kind
        envelope = self._call("Acs_Stations", params, background=True)
        return self._table_output(envelope)

    def address_validation(
        self,
        *,
        address: str,
        address_id: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Validate / geocode an address via ``ACS_Address_Validation``."""
        envelope = self._call(
            "ACS_Address_Validation",
            {
                "Address": address,
                "AddressID": address_id,
                "Language": language,
            },
        )
        rows = envelope.get("ACSValueOutput") or []
        if not rows:
            return {}
        objects = rows[0].get("ACSObjectOutput") or []
        return objects[0] if objects else {}

    def find_station_by_zip(
        self,
        *,
        zip_code: str,
        country: str = "GR",
        language: str = "GR",
    ) -> list[dict[str, Any]]:
        """Resolve a zip to its serving ACS station."""
        envelope = self._call(
            "ACS_Find_Station_By_Zip_Code",
            {
                "Zip_Code": zip_code,
                "Country": country,
                "language": language,
            },
        )
        return self._table_output(envelope)

    def area_find_by_zip_code(
        self,
        *,
        zip_code: str,
        country: str = "GR",
        language: str = "GR",
        show_only_inaccessible: int = 0,
    ) -> list[dict[str, Any]]:
        """List the areas served by a given zip."""
        envelope = self._call(
            "ACS_Area_Find_By_Zip_Code",
            {
                "Zip_Code": zip_code,
                "Country": country,
                "Language": language,
                "Show_Only_Inaccessible_Areas": show_only_inaccessible,
            },
        )
        return self._table_output(envelope)

    def price_calculation(self, params: dict[str, Any]) -> dict[str, Any]:
        """Quote a shipping cost via ``ACS_Price_Calculation``."""
        merged = {"Billing_Code": self.billing_code, **params}
        envelope = self._call("ACS_Price_Calculation", merged)
        return self._value_output(envelope)

    def cod_beneficiary_info(
        self,
        *,
        cod_payment_date: str = "",
        user_locals: str = "GR",
    ) -> list[dict[str, Any]]:
        """List COD payouts owed to us as of ``cod_payment_date`` (YYYY-MM-DD)."""
        envelope = self._call(
            "ACS_COD_Beneficiary_Info",
            {"COD_Payment_Date": cod_payment_date, "User_locals": user_locals},
        )
        return self._table_output(envelope)


# ---------------------------------------------------------------------------
# PDF helpers
# ---------------------------------------------------------------------------


def _decode_pdf(envelope: dict[str, Any], *, key: str, alias: str) -> bytes:
    """Decode the base64 PDF blob from an ACS print response.

    ACS varies the wire shape per alias. Three layouts have been
    observed against the live stage env:

    * ``ACS_Print_Voucher`` — single base64 string at
      ``ACSValueOutput[0]['ACSObjectOutput']``.
    * ``ACS_Print_Pickup_List`` — nested dict at
      ``ACSValueOutput[0]['ACSObjectOutput']`` with ``PDFData``
      holding the base64 string (and ``Mass_Voucher_No`` echoed
      back for cross-checking).
    * ``ACS_POD_FROM_REFERENCE_NO`` — top-level
      ``ACSObjectOutput`` array keyed by voucher number (the
      shape originally documented in the PDF spec).

    All three are accepted so a future server-side normalisation
    doesn't regress us and the original PDF-based test fixtures
    keep working.
    """
    candidates: list[str] = []

    value_output = envelope.get("ACSValueOutput") or []
    for entry in value_output:
        if not isinstance(entry, dict):
            continue
        blob = entry.get("ACSObjectOutput")
        if isinstance(blob, str) and blob:
            candidates.append(blob)
        elif isinstance(blob, dict):
            nested = blob.get("PDFData") or blob.get(key) or blob.get(str(key))
            if isinstance(nested, str) and nested:
                candidates.append(nested)

    object_output = envelope.get("ACSObjectOutput") or []
    if isinstance(object_output, list):
        for entry in object_output:
            if not isinstance(entry, dict):
                continue
            blob = entry.get(key) or entry.get(str(key))
            if isinstance(blob, str) and blob:
                candidates.append(blob)

    last_exc: Exception | None = None
    for b64 in candidates:
        try:
            return base64.b64decode(b64)
        except (TypeError, ValueError) as exc:
            # Try the next candidate — ACS occasionally surfaces an
            # empty / malformed blob in the first slot while the real
            # PDF lives in a later one. Raising on the first failure
            # would discard a valid blob behind it.
            last_exc = exc
            continue

    if last_exc is not None:
        raise AcsAPIError(
            alias=alias,
            error_message=(
                f"ACS returned only undecodable PDF blobs for key {key!r}: "
                f"{last_exc}"
            ),
        ) from last_exc

    raise AcsAPIError(
        alias=alias,
        error_message=f"ACS response contained no PDF blob for key {key!r}.",
    )
