"""The Data Manager API HTTP call, and the access token it needs.

Auth is the platform's one Google Cloud service account
(``settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON``): one authorised
session per process, which refreshes its token when it is not valid. Each store
adds the account's email as a user of its Google Ads account, so there is no
developer token and no per-store credential.

``send`` returns the status and the parsed body of an answer Google gave
for good, and raises ``GoogleAdsDmTransientError`` for what Google's "Understand API errors" page
says to retry with exponential backoff (UNAVAILABLE, INTERNAL,
DEADLINE_EXCEEDED, UNKNOWN, ABORTED, and RESOURCE_EXHAUSTED when it is the
per-minute limit), and for a token request google-auth marks retryable, so
the mapping lives here, not in the shared recorder
(GA4's Measurement Protocol answers 2xx to everything). Nothing here carries
the access token or the key into an error message: ``requests`` and
``google.auth`` errors are dropped (``from None``), not chained.
"""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import requests
from django.conf import settings
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport.requests import AuthorizedSession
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


@functools.cache
def _session(key_json: str) -> AuthorizedSession:
    """The authorised session of the key *key_json*, built once per process
    (the argument is the cache key, so a changed setting is a new session).

    ``google.auth.transport.requests.AuthorizedSession`` (google-auth 2.63,
    ``transport/requests.py``) asks the credentials for a token before each
    request (``credentials.before_request`` refreshes one that is not valid
    and sets the ``Authorization`` header), and on a 401 refreshes and sends
    the request again, at most ``max_refresh_attempts`` (2) times. Its
    ``refresh_timeout`` argument is stored and never read; the refresh uses
    the ``timeout`` of the request it belongs to (``request`` passes it to
    the refresh with ``functools.partial``), so ``send`` names the
    platform's timeout and bounds the token call as well as the POST.
    """
    try:
        info = json.loads(key_json)
        if not isinstance(info, dict):
            raise TypeError("not an object")
        credentials = service_account.Credentials.from_service_account_info(
            info, scopes=[settings.GOOGLE_DATA_MANAGER_SCOPE]
        )
    except ValueError, TypeError:
        raise GoogleAdsDmRequestError(
            "GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON is not a service "
            "account key"
        ) from None
    return AuthorizedSession(credentials)


@dataclass(frozen=True)
class IngestAnswer:
    """What Google answered to ``events:ingest``: the HTTP status and the
    JSON object of the body (empty when it is not one).

    A 2xx is the verdict of the synchronous validation only: Google goes on
    processing each destination after answering, and the request's status
    and diagnostics are read later with the ``requestId``
    (<https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events>).
    """

    status: int
    body: dict[str, Any]

    @property
    def request_id(self) -> str:
        """The ``requestId`` of a successful request."""
        return str(self.body.get("requestId") or "")

    @property
    def field_warnings(self) -> list[tuple[str, str]]:
        """``(field, description)`` of each optional field Google did not
        accept: paths and descriptions, never the values."""
        return [
            (str(warning.get("field", "")), str(warning.get("description", "")))
            for warning in self.body.get("fieldWarnings") or []
            if isinstance(warning, dict)
        ]

    @property
    def error_detail(self) -> str:
        """Google's ``error.message`` and each ``fieldViolations`` entry's
        ``field`` path and ``description`` (never a value); empty when the
        answer carries no error."""
        error = _error_of(self.body)
        parts = [str(error["message"])] if error.get("message") else []
        for detail in error.get("details") or []:
            if not isinstance(detail, dict):
                continue
            parts.extend(
                f"{violation.get('field', '')}: "
                f"{violation.get('description', '')}"
                for violation in detail.get("fieldViolations") or []
                if isinstance(violation, dict)
            )
        return "; ".join(parts)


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


def send(body: dict[str, Any], *, validate_only: bool = False) -> IngestAnswer:
    """POST *body* to ``events:ingest``; return the answer Google gave for
    good. With *validate_only* Google validates the request and does not
    execute it.

    Raises:
        GoogleAdsDmTransientError: no answer came back (connection error,
            timeout), the token endpoint refused the token request in a way
            google-auth marks retryable, or Google answered with a status it
            says to retry (see the module docstring; the error carries that
            answer)
        GoogleAdsDmRequestError: the request could not be made at all
    """
    session = _session(settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON)
    try:
        response = session.post(
            settings.GOOGLE_DATA_MANAGER_INGEST_ENDPOINT,
            json={**body, "validateOnly": True} if validate_only else body,
            timeout=settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS,
        )
    except google_auth_exceptions.TransportError:
        raise GoogleAdsDmTransientError(
            "No answer from Google's token endpoint", answer=None
        ) from None
    except google_auth_exceptions.RefreshError as exc:
        # ``retryable`` is google-auth's verdict on the token endpoint's
        # answer (``google.oauth2._client._can_retry``: HTTP 408, 429, 500,
        # 503 or 504, or OAuth's ``server_error``,
        # ``temporarily_unavailable`` and ``internal_failure``).
        if exc.retryable:
            raise GoogleAdsDmTransientError(
                "Google's token endpoint refused the token request, to retry",
                answer=None,
            ) from None
        raise GoogleAdsDmRequestError(
            "Google refused the service account's token request"
        ) from None
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise GoogleAdsDmTransientError(
            f"No answer from the Data Manager API ({type(exc).__name__})",
            answer=None,
        ) from None
    except requests.RequestException as exc:
        raise GoogleAdsDmRequestError(
            f"The request to the Data Manager API could not be made "
            f"({type(exc).__name__})"
        ) from None
    answer = IngestAnswer(
        status=response.status_code, body=_answer_json(response)
    )
    if _is_transient(answer.status, _error_of(answer.body)):
        raise GoogleAdsDmTransientError(
            f"The Data Manager API answered HTTP {answer.status}, to retry",
            answer=answer,
        )
    return answer
