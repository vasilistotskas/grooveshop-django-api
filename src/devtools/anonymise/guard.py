"""The anonymiser runs on staging only.

Both the engine and the credential sweep refuse to run anywhere else; the
check lives here so neither imports the other for it.
"""

from __future__ import annotations

from django.conf import settings

STAGING_ENV = "staging"


class NotStaging(RuntimeError):
    """The anonymiser was asked to run outside staging."""


def require_staging() -> None:
    if settings.SYSTEM_ENV != STAGING_ENV:
        raise NotStaging(
            f"SYSTEM_ENV is {settings.SYSTEM_ENV!r}: refusing to anonymise "
            f"a database outside {STAGING_ENV!r}"
        )
