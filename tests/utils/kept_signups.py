"""A sign-up that waits for its code (``user.kept_signup``), in tests."""

from __future__ import annotations

import json
import re

from django.core import mail
from django.core.cache import cache
from django.test import Client

from user.kept_signup import KEPT_PREFIX


def end_waits() -> None:
    """As if a while had passed for every wait and limit counted in Redis,
    the kept sign-ups left alone: they are there too."""
    raw_keys = cache.keys()
    cache.delete_raw_keys([k for k in raw_keys if KEPT_PREFIX not in k])


def kept() -> list[str]:
    """The kept sign-ups of this store, by their keys in Redis."""
    raw_keys = cache.keys()
    return [key for key in raw_keys if KEPT_PREFIX in key]


def enter_code(
    signed_up, address: str, *, client: Client | None = None, **headers: str
):
    """Enter the code mailed to *address* for the sign-up that *signed_up*
    answered, which makes its account."""
    [*_, message] = [m for m in mail.outbox if m.to == [address]]
    match = re.search(r"\b(\d{6})\b", message.body)
    assert match, message.body
    end_waits()
    return (client or Client()).post(
        "/_allauth/app/v1/auth/email/verify",
        data=json.dumps({"key": match[1]}),
        content_type="application/json",
        headers={
            "X-Session-Token": signed_up.json()["meta"]["session_token"],
            **headers,
        },
    )
