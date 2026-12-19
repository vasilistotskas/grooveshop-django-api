"""The Resend HTTP API: ``POST https://api.resend.com/emails`` sends,
``DELETE https://api.resend.com/suppressions/{email}`` lifts a suppression.

One request per message, authenticated by the key of the team that owns the
sending domain: a store that sends from its own verified domain uses the key
on its ``Tenant`` row, every other store and the platform's own mail use
``settings.RESEND_API_KEY``. There is no fallback between the two, because
the wrong team cannot send for the other's domain.

Failures are ``requests`` exceptions, so ``core.retry`` already knows what to
do with them: a timeout, a dropped connection, a 5xx and a 429 are retried by
the calling task, any other 4xx is permanent. Neither the key nor a body is
ever logged or put in an exception message. A removal fails with
``SuppressionNotRemoved`` instead: no task retries it, and its URL holds the
address, which a ``requests`` error would quote.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from emails import sender
from tenant.credentials import tenant_resend_api_key

API_URL = "https://api.resend.com/emails"
#: ``/suppressions/{id or email}``: the team's suppression list
#: (https://resend.com/docs/api-reference/suppressions/remove-suppression).
SUPPRESSIONS_URL = "https://api.resend.com/suppressions"
IDEMPOTENCY_HEADER = "Idempotency-Key"
#: The two hidden tags every message carries, which is how a provider event
#: finds its log row. They are tags, never headers: a header is visible.
SCHEMA_TAG = "schema"
LOG_TAG = "log"
#: Resend's own error ``name`` (``validation_error``, ...): a fixed token,
#: safe to log, unlike the message that can quote a field.
_ERROR_NAME = re.compile(r"[a-z_]{1,64}")
#: The error a removal of an address the list does not hold answers, with
#: 404 (https://resend.com/docs/api-reference/errors).
NOT_FOUND = "not_found"


class ResendNotConfigured(ImproperlyConfigured):
    """No key for the team that must carry this message. Permanent: not a
    class a task retries."""


class SuppressionNotRemoved(Exception):
    """Resend did not confirm a removal: it could not be reached, refused
    it, or answered without saying it deleted the suppression. Nothing
    proves the address left its list. The message is the failure's kind and
    status only, never the address."""


def api_key() -> str:
    """The key of the Resend team that owns this message's sending domain.

    A store with its own verified domain needs its own key and never reaches
    for the platform's (a domain the platform's team does not own is refused
    by Resend); anyone else sends through the platform's team.
    """
    if sender.own_sender():
        key = tenant_resend_api_key()
        if not key:
            raise ResendNotConfigured(
                "The store sends from its own verified domain but has no "
                "Resend API key (Tenant.resend_api_key)."
            )
        return key
    if not settings.RESEND_API_KEY:
        raise ResendNotConfigured("RESEND_API_KEY is not set.")
    return settings.RESEND_API_KEY


def send(payload: Mapping[str, Any], *, message_ref: uuid.UUID) -> str:
    """Post *payload* and return Resend's id for the message.

    *message_ref* is the idempotency key, so a request repeated within
    Resend's 24 hour window (a retry after a lost response) cannot send a
    second message.
    """
    response = requests.post(
        API_URL,
        json=payload,
        headers={
            "Authorization": f"Bearer {api_key()}",
            IDEMPOTENCY_HEADER: str(message_ref),
        },
        timeout=settings.EMAIL_SEND_TIMEOUT,
    )
    if not response.ok:
        raise requests.HTTPError(_failure_text(response), response=response)
    return response.json()["id"]


def remove_suppression(address: str) -> None:
    """Take *address* off the suppression list of the team that sends this
    store's mail (the same key as :func:`send`).

    Returns when Resend confirms the removal (``"deleted": true``) or
    answers 404 with its ``not_found`` error: its list holds no suppression
    of the address (it was never there, or was already removed), which is
    the state the caller needs. Anything else raises
    :class:`SuppressionNotRemoved`, a 404 without Resend's error body (a
    proxy's page, an empty answer) included, so a caller deletes its own
    record only once the provider's list no longer holds the address.

    The address is part of the request's URL, and ``requests`` quotes the
    URL in its connection and timeout errors, so such an error is replaced
    by one that names only its class (``from None``: the original is not
    chained either). No exception from here carries the address.
    """
    try:
        response = requests.delete(
            f"{SUPPRESSIONS_URL}/{quote(address, safe='@')}",
            headers={"Authorization": f"Bearer {api_key()}"},
            timeout=settings.EMAIL_SEND_TIMEOUT,
        )
    except requests.RequestException as error:
        raise SuppressionNotRemoved(
            f"Resend could not be reached ({type(error).__name__})"
        ) from None
    if (
        response.status_code == HTTPStatus.NOT_FOUND
        and _error_name(response) == NOT_FOUND
    ):
        return
    if not response.ok:
        raise SuppressionNotRemoved(_failure_text(response))
    try:
        confirmed = response.json().get("deleted") is True
    except ValueError, AttributeError:
        confirmed = False
    if not confirmed:
        raise SuppressionNotRemoved(f"Resend answered {response.status_code}")


def _error_name(response: requests.Response) -> str:
    """Resend's error ``name`` in *response*'s body, or ``""`` when the
    body is not Resend's error (not JSON, no name, not a token)."""
    try:
        candidate = response.json().get("name", "")
    except ValueError, AttributeError:
        return ""
    if isinstance(candidate, str) and _ERROR_NAME.fullmatch(candidate):
        return candidate
    return ""


def _failure_text(response: requests.Response) -> str:
    """``Resend answered 422 validation_error``: the status and Resend's
    error name, never the message or the request."""
    name = _error_name(response)
    return f"Resend answered {response.status_code}{f' {name}' if name else ''}"
