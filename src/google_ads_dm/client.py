"""The Data Manager API HTTP call, and the access token it needs.

Auth is the platform's one Google Cloud service account
(``settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON``): one credentials
object per process, refreshed only when its token is not valid. Each store
adds the account's email as a user of its Google Ads account, so there is no
developer token and no per-store credential.

``send`` returns the status of an answer Google gave for good, and raises
``GoogleAdsDmTransientError`` for what Google's "Understand API errors" page
says to retry with exponential backoff (UNAVAILABLE, INTERNAL,
DEADLINE_EXCEEDED, UNKNOWN, ABORTED, and RESOURCE_EXHAUSTED when it is the
per-minute limit), so the mapping lives here, not in the shared recorder
(GA4's Measurement Protocol answers 2xx to everything). Nothing here carries
the access token or the key into an error message: ``requests`` and
``google.auth`` errors are dropped (``from None``), not chained.
"""

from __future__ import annotations

import functools
import json
from http import HTTPStatus
from typing import Any

import requests
from django.conf import settings
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from google_ads_dm.exceptions import (
    GoogleAdsDmRequestError,
    GoogleAdsDmTransientError,
)

# <https://developers.google.com/data-manager/api/devguides/concepts/understand-errors>
_TRANSIENT_HTTP_STATUSES = frozenset(
    {
        HTTPStatus.REQUEST_TIMEOUT,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
        HTTPStatus.GATEWAY_TIMEOUT,
    }
)
# ``error.status`` of the body, for a retryable code the HTTP status alone
# does not tell from a refusal (ABORTED is a 409, like ALREADY_EXISTS).
_TRANSIENT_GRPC_STATUSES = frozenset(
    {"UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED", "UNKNOWN", "ABORTED"}
)
# ``quota_limit`` in the ``ErrorInfo`` of a RESOURCE_EXHAUSTED answer that
# is the daily quota: it resets at midnight Pacific Time, so a retry within
# minutes fails again. The per-minute limit is
# ``IngestionMutateRequestsPerMinutePerProject``.
_DAILY_QUOTA_LIMIT = "IngestionMutateRequestsPerDayPerProject"


class _BoundedRequest(Request):
    """``google.auth``'s transport with the platform's timeout unless a call
    names one: its own default is 120 s, and the order's lock is held across
    the refresh, which asks for none."""

    def __call__(
        self,
        url,
        method="GET",
        body=None,
        headers=None,
        timeout=None,
        **kwargs,
    ):
        return super().__call__(
            url,
            method,
            body,
            headers,
            timeout=(
                settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS
                if timeout is None
                else timeout
            ),
            **kwargs,
        )


@functools.cache
def _credentials(key_json: str) -> service_account.Credentials:
    """The credentials of the key *key_json*, built once per process (the
    argument is the cache key, so a changed setting is a new object)."""
    try:
        info = json.loads(key_json)
        if not isinstance(info, dict):
            raise TypeError("not an object")
        return service_account.Credentials.from_service_account_info(
            info, scopes=[settings.GOOGLE_DATA_MANAGER_SCOPE]
        )
    except ValueError, TypeError:
        raise GoogleAdsDmRequestError(
            "GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON is not a service "
            "account key"
        ) from None


def _access_token() -> str:
    credentials = _credentials(
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON
    )
    if not credentials.valid:
        try:
            credentials.refresh(_BoundedRequest())
        except google_auth_exceptions.TransportError:
            raise GoogleAdsDmTransientError(
                "No answer from Google's token endpoint"
            ) from None
        except google_auth_exceptions.RefreshError:
            raise GoogleAdsDmRequestError(
                "Google refused the service account's token request"
            ) from None
    if not credentials.token:
        raise GoogleAdsDmRequestError(
            "Google answered the service account's token request without "
            "a token"
        )
    return credentials.token


def _answer_json(response: requests.Response) -> dict[str, Any]:
    """The answer's JSON object; empty when the body is not one (a proxy's
    HTML page)."""
    try:
        parsed = response.json()
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _is_daily_quota(error: dict[str, Any]) -> bool:
    """Whether a RESOURCE_EXHAUSTED *error* names the daily quota in an
    ``ErrorInfo`` detail's ``metadata.quota_limit``."""
    return any(
        isinstance(detail, dict)
        and isinstance(detail.get("metadata"), dict)
        and detail["metadata"].get("quota_limit") == _DAILY_QUOTA_LIMIT
        for detail in error.get("details") or []
    )


def _error_of(answer: dict[str, Any]) -> dict[str, Any]:
    """The ``error`` object of an answer; empty when it has none."""
    error = answer.get("error")
    return error if isinstance(error, dict) else {}


def _is_transient(status: int, error: dict[str, Any]) -> bool:
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return not _is_daily_quota(error)
    return (
        status in _TRANSIENT_HTTP_STATUSES
        or error.get("status") in _TRANSIENT_GRPC_STATUSES
    )


def send(body: dict[str, Any], *, validate_only: bool = False) -> int:
    """POST *body* to ``events:ingest``; return the HTTP status Google
    answered for good. With *validate_only* Google validates and ingests
    nothing.

    Raises:
        GoogleAdsDmTransientError: no answer came back (connection error,
            timeout), or Google answered with a status it says to retry
            (see the module docstring)
        GoogleAdsDmRequestError: the request could not be made at all
    """
    token = _access_token()
    try:
        response = requests.post(
            settings.GOOGLE_DATA_MANAGER_INGEST_ENDPOINT,
            json={**body, "validateOnly": True} if validate_only else body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS,
        )
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise GoogleAdsDmTransientError(
            f"No answer from the Data Manager API ({type(exc).__name__})"
        ) from None
    except requests.RequestException as exc:
        raise GoogleAdsDmRequestError(
            f"The request to the Data Manager API could not be made "
            f"({type(exc).__name__})"
        ) from None
    status = response.status_code
    if _is_transient(status, _error_of(_answer_json(response))):
        raise GoogleAdsDmTransientError(
            f"The Data Manager API answered HTTP {status}, to retry"
        )
    return status
