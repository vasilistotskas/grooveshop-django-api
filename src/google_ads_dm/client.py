"""The Data Manager API HTTP call, and the access token it needs.

Auth is keyless (Workload Identity Federation): the platform's one Google
Cloud service account has no key. ``settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE``
is the path of a credential configuration (Google's ``external_account``
format, not a secret) with which google-auth exchanges the pod's projected
Kubernetes service account token at Google's Security Token Service and
then impersonates the service account for a Data Manager access token. One
authorised session per process, which refreshes its token when it is not
valid. Each store adds the service account's email as a user of its Google
Ads account, so there is no developer token and no per-store credential.

``send`` returns the status and the parsed body of an answer Google gave
for good, and raises ``GoogleAdsDmTransientError`` for what Google's "Understand API errors" page
says to retry with exponential backoff (UNAVAILABLE, INTERNAL,
DEADLINE_EXCEEDED, UNKNOWN, ABORTED, and RESOURCE_EXHAUSTED when it is the
per-minute limit), and for a token call (the exchange or the impersonation)
answered with one of the statuses google-auth retries for its own token
endpoint, so the mapping lives here, not in the shared recorder
(GA4's Measurement Protocol answers 2xx to everything). Nothing here carries
a token into an error message: ``requests`` and ``google.auth`` errors are
dropped (``from None``), not chained.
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
from google.auth import identity_pool
from google.auth import transport as google_auth_transport
from google.auth.transport import requests as google_auth_requests
from google.auth.transport.requests import AuthorizedSession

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
# The ``type`` of a credential configuration (``google.auth._default``).
_EXTERNAL_ACCOUNT_TYPE = "external_account"
# What ``external_account.Credentials`` needs for the exchange and the
# impersonation, none of which it checks when it is built.
_REQUIRED_TEXT = (
    "audience",
    "subject_token_type",
    "token_url",
    "service_account_impersonation_url",
)


class _TokenRequest(google_auth_requests.Request):
    """google-auth's HTTP transport for the token calls, which marks an
    answer to retry.

    The exchange (``google.oauth2.sts``) raises ``OAuthError`` for any
    answer that is not 200, and the impersonation
    (``google.auth.impersonated_credentials``) a ``RefreshError`` that is
    never ``retryable``: neither tells a 503 from a refusal. This raises a
    retryable ``RefreshError`` for a status in google-auth's own
    ``DEFAULT_RETRYABLE_STATUS_CODES`` (408, 429, 500, 503, 504: what
    ``google.oauth2._client`` retries for a token endpoint) before either
    reads the answer.
    """

    def __call__(
        self, *args: Any, **kwargs: Any
    ) -> google_auth_transport.Response:
        response = super().__call__(*args, **kwargs)
        if (
            response.status
            in google_auth_transport.DEFAULT_RETRYABLE_STATUS_CODES
        ):
            raise google_auth_exceptions.RefreshError(
                f"The token call answered HTTP {response.status}",
                retryable=True,
            )
        return response


@functools.cache
def _credentials(path: str) -> identity_pool.Credentials:
    """The identity-pool credentials of the credential configuration at
    *path*, read once per process (the argument is the cache key, so a
    changed setting is new credentials; a failure is not cached).

    The file is the platform's own (a ConfigMap), so the ``type`` check is
    the validation Google asks for a configuration from elsewhere. Nothing
    is fetched here: the projected token is read at the first refresh.

    Raises:
        GoogleAdsDmRequestError: the file cannot be read, is not an
            ``external_account`` configuration google-auth accepts, or names
            no service account to impersonate (the one each store adds in
            Google Ads)
    """
    try:
        with open(path, encoding="utf-8") as config_file:
            info = json.load(config_file)
    except OSError:
        raise GoogleAdsDmRequestError(
            "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE cannot be read"
        ) from None
    except ValueError:
        raise _not_a_configuration() from None
    if not _is_file_sourced_configuration(info):
        raise _not_a_configuration()
    try:
        credentials = identity_pool.Credentials.from_info(
            info, scopes=[settings.GOOGLE_DATA_MANAGER_SCOPE]
        )
    except ValueError:
        raise _not_a_configuration() from None
    if not credentials.service_account_email:
        raise GoogleAdsDmRequestError(
            "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE names no service account "
            "to impersonate"
        )
    return credentials


def _is_file_sourced_configuration(info: object) -> bool:
    """*info* has the shape the platform's configuration has: an
    ``external_account`` whose subject token is a plain-text file (the
    projected token), which names the provider, the token endpoint and the
    service account to impersonate.

    google-auth checks none of the types itself (``Credentials.from_info``
    calls ``.get`` on ``credential_source["format"]`` and ``.rfind`` on the
    impersonation URL, an ``AttributeError`` on anything else).
    """
    if not isinstance(info, dict) or info.get("type") != _EXTERNAL_ACCOUNT_TYPE:
        return False
    source = info.get("credential_source")
    return (
        all(isinstance(info.get(field), str) for field in _REQUIRED_TEXT)
        and isinstance(source, dict)
        and isinstance(source.get("file"), str)
        and source.get("format") == {"type": "text"}
    )


def _not_a_configuration() -> GoogleAdsDmRequestError:
    return GoogleAdsDmRequestError(
        "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE is not an external_account "
        "credential configuration"
    )


@functools.cache
def _session(path: str) -> AuthorizedSession:
    """The authorised session of the credential configuration at *path*,
    built once per process.

    ``google.auth.transport.requests.AuthorizedSession`` (google-auth 2.63,
    ``transport/requests.py``) asks the credentials for a token before each
    request (``credentials.before_request`` refreshes one that is not valid
    and sets the ``Authorization`` header), and on a 401 refreshes and sends
    the request again, at most ``max_refresh_attempts`` (2) times. Its
    ``refresh_timeout`` argument is stored and never read; the refresh uses
    the ``timeout`` of the request it belongs to (``request`` passes it to
    the refresh with ``functools.partial``), so ``send`` names the
    platform's timeout and bounds each token call (the exchange and the
    impersonation) as well as the POST.
    """
    return AuthorizedSession(_credentials(path), auth_request=_TokenRequest())


def service_account_email() -> str:
    """The platform's service account: the user every store adds to its
    Google Ads account (``docs/google-ads-data-manager.md``), as the
    credential configuration's ``service_account_impersonation_url`` names
    it (google-auth's ``service_account_email``).

    ``""`` when the setting is empty or its file is not a usable
    configuration (the send then fails with its own reason).
    """
    path = settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE
    if not path:
        return ""
    try:
        return _credentials(path).service_account_email
    except GoogleAdsDmRequestError:
        return ""


def _token_refused() -> GoogleAdsDmRequestError:
    return GoogleAdsDmRequestError(
        "No access token for the platform's service account: Google refused "
        "the token request, or the pod has no projected token to exchange"
    )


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
            timeout), a token call was answered with a status to retry
            (``_TokenRequest``), or Google answered with a status it says to
            retry (see the module docstring; the error carries that answer)
        GoogleAdsDmRequestError: the request could not be made at all (the
            credential configuration is unusable, or the token request was
            refused for good)
    """
    session = _session(settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE)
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
        # ``retryable`` is ``_TokenRequest``'s verdict on a token call's
        # answer; any other ``RefreshError`` is the impersonation refused
        # (``generateAccessToken`` not 200) or no projected token to
        # exchange (``identity_pool``'s file supplier).
        if exc.retryable:
            raise GoogleAdsDmTransientError(
                "Google's token endpoint refused the token request, to retry",
                answer=None,
            ) from None
        raise _token_refused() from None
    except google_auth_exceptions.OAuthError:
        # The exchange refused (``google.oauth2.sts``: any answer but 200
        # that ``_TokenRequest`` let through).
        raise _token_refused() from None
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
