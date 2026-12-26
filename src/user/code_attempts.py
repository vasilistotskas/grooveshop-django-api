"""Daily limits on the codes mailed to an address.

* :class:`CodeAttempts`: how many wrong codes an address takes in a day
  (``settings.CODE_ATTEMPTS_PER_DAY``), across codes, sessions and callers,
  beside allauth's attempts per code. Each purpose has its own count, so one
  never uses up another's: the sign-in code, the code that proves an address
  (a sign-up's, a customer's new address), the code that confirms it is you.
* :class:`SignUpMails`: how many mails sign-ups send to an address in a day
  (``settings.SIGN_UP_MAILS_PER_DAY``).

What they share:

* **Counted first.** ``take`` adds one before anything is looked at, in one Redis
  script, so requests at the same moment cannot pass the limit together. A right
  code gives its attempt back.
* **The same for every address**, with an account or without: 429, whatever the
  code, and no code is mailed that could not be used.
* The day begins with the first one; a refused one does not extend it.
* The keys are strict (``core.cache_backend``): with Redis unreachable the call
  answers 503. They hold the address as a hash, and are the store's own.

``user.counted_codes`` has the views; ``user.adapter`` refuses the mails; the
command ``clear_address_limits`` lifts the limits of one address.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import Final, NoReturn

from allauth.core.exceptions import ImmediateHttpResponse
from allauth.headless.internal.restkit.response import ErrorResponse
from django.conf import settings
from django.core import cache as django_cache
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from rest_framework import status

from core.cache_backend import STRICT_NAMESPACE
from core.utils.email import fold_mailbox

logger = logging.getLogger(__name__)

SIGN_IN: Final = "sign_in"
PROVE_ADDRESS: Final = "prove_address"
REAUTHENTICATE: Final = "reauthenticate"

_DAY = int(timedelta(days=1).total_seconds())


class _DailyLimit:
    #: The error's code in the 429; allauth's own 429 says ``status`` alone.
    code: str

    def __init__(
        self, name: str, limit: int, address: str, text: StrOrPromise
    ) -> None:
        self._name = name
        self._limit = limit
        self.text = text
        self._digest = hashlib.sha256(
            fold_mailbox(address.strip()).encode()
        ).hexdigest()
        self._key = (
            f"{STRICT_NAMESPACE}daily_limit:window:{name}:{self._digest}"
        )
        self._window: str | None = None

    def take(self) -> bool:
        """Count one more; False when the day's are used up."""
        taken, window, first_over = django_cache.cache.take_in_window(
            self._key, _DAY, limit=self._limit
        )
        if first_over:
            logger.warning(
                "A daily limit of an address is used up",
                extra={
                    "limit": self._name,
                    "address_hash": self._digest[:12],
                },
            )
        if taken <= self._limit:
            self._window = window
            return True
        return False

    def used_up(self) -> bool:
        return django_cache.cache.window_count(self._key) >= self._limit

    def clear(self) -> bool:
        """Begin the day again; False when nothing was counted."""
        return django_cache.cache.delete(self._key)

    def error(self) -> ValidationError:
        return ValidationError(self.text, code=self.code)

    def response(self, request: HttpRequest) -> HttpResponse:
        """429 with the reason: allauth's error shape on the headless API, a
        page of the store otherwise."""
        if hasattr(getattr(request, "allauth", None), "headless"):
            return ErrorResponse(
                request,
                exception=self.error(),
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        return render(
            request,
            "429.html",
            {"reason": self.text},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    def refuse(self, request: HttpRequest) -> NoReturn:
        raise ImmediateHttpResponse(self.response(request))


class CodeAttempts(_DailyLimit):
    code = "code_attempts_used_up"

    _TEXTS: Final = {
        SIGN_IN: _(
            "Too many wrong codes were entered for this address today. Sign "
            "in another way, or try again tomorrow."
        ),
        PROVE_ADDRESS: _(
            "Too many wrong codes were entered for this address today. Try "
            "again tomorrow."
        ),
        REAUTHENTICATE: _(
            "Too many wrong codes were entered for this address today. "
            "Confirm that it is you another way, or try again tomorrow."
        ),
    }

    def __init__(self, purpose: str, address: str) -> None:
        super().__init__(
            f"code_attempts:{purpose}",
            settings.CODE_ATTEMPTS_PER_DAY[purpose],
            address,
            self._TEXTS[purpose],
        )

    def give_back(self) -> None:
        """The code was right (or not entered): return the try this instance
        took, only if that day's window is still the one running."""
        if self._window is None:
            return
        window, self._window = self._window, None
        django_cache.cache.uncount_in_window(self._key, window)

    def refuse_if_used_up(self, request: HttpRequest) -> None:
        if self.used_up():
            self.refuse(request)


class SignUpMails(_DailyLimit):
    code = "sign_up_mails_used_up"

    def __init__(self, address: str) -> None:
        super().__init__(
            "sign_up_mails",
            settings.SIGN_UP_MAILS_PER_DAY,
            address,
            _(
                "Too many emails were sent to this address today. Read the "
                "last one, or try again tomorrow."
            ),
        )


def clear_limits(address: str) -> list[str]:
    """Lift every daily limit of the address in this store. The names of those
    that had a count."""
    limits = {
        **{
            purpose: CodeAttempts(purpose, address)
            for purpose in settings.CODE_ATTEMPTS_PER_DAY
        },
        "sign_up_mails": SignUpMails(address),
    }
    return [name for name, limit in limits.items() if limit.clear()]
