"""``core.retry.is_sending_credentials_refused``: our own credentials
refused, told apart from a refusal of the recipient (django#1130)."""

from __future__ import annotations

import smtplib

import pytest
import requests

from core.retry import is_sending_credentials_refused


def _http(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError("Resend answered", response=response)


@pytest.mark.parametrize(
    ("error", "refused"),
    [
        (smtplib.SMTPAuthenticationError(535, b"no"), True),
        (_http(401), True),
        (_http(403), True),
        (smtplib.SMTPRecipientsRefused({"a@b.test": (550, b"no")}), False),
        (smtplib.SMTPSenderRefused(550, b"no", "a@b.test"), False),
        (_http(422), False),
        (_http(429), False),
        (requests.HTTPError("no response"), False),
        (requests.ConnectionError("down"), False),
    ],
    ids=[
        "smtp-auth",
        "http-401",
        "http-403",
        "recipient",
        "sender",
        "http-422",
        "http-429",
        "http-without-response",
        "connection",
    ],
)
def test_only_our_credentials_count(error, refused):
    assert is_sending_credentials_refused(error) is refused
