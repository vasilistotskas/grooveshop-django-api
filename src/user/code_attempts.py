"""A daily limit on code attempts, per address and purpose.

A code mailed to an address allows a few attempts of its own (allauth's). This
counts them over a day, across codes, sessions and callers: past
``settings.CODE_ATTEMPTS_PER_DAY`` a code entered for the address answers 429,
and no code is mailed that could not be used. Each purpose has its own count, so
one never uses up another's.

* **Counted first.** ``take`` adds one before the code is looked at, in one Redis
  script, so requests at the same moment cannot pass the limit together. A right
  code gives its attempt back.
* **The same for every address**, with an account or without: the count is of what
  was entered for it, and the answer does not look at the code.
* The day begins with the first attempt; a refused one does not extend it.
* The key is strict (``core.cache_backend``): with Redis unreachable the call
  answers 503. It holds the address as a hash, and is the store's own.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import Final

from allauth.headless.internal.restkit.response import ErrorResponse
from django.conf import settings
from django.core import cache as django_cache
from django.core.exceptions import ValidationError
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from rest_framework import status

from core.cache_backend import STRICT_NAMESPACE
from core.utils.email import fold_mailbox

logger = logging.getLogger(__name__)

SIGN_IN: Final = "sign_in"

#: allauth's own 429 says ``status`` alone; this one also says why.
USED_UP_CODE = "code_attempts_used_up"
USED_UP = _(
    "Too many wrong codes were entered for this address today. Sign in "
    "another way, or try again tomorrow."
)

_DAY = int(timedelta(days=1).total_seconds())


class CodeAttempts:
    def __init__(self, purpose: str, address: str) -> None:
        self._purpose = purpose
        self._limit: int = settings.CODE_ATTEMPTS_PER_DAY[purpose]
        self._digest = hashlib.sha256(
            fold_mailbox(address.strip()).encode()
        ).hexdigest()
        self._key = f"{STRICT_NAMESPACE}code_attempts:{purpose}:{self._digest}"

    def take(self) -> bool:
        """Count one more attempt; False when the day's are used up."""
        taken = django_cache.cache.count_in_window(self._key, _DAY)
        if taken == self._limit + 1:
            logger.warning(
                "The day's code attempts for an address are used up",
                extra={
                    "purpose": self._purpose,
                    "address_hash": self._digest[:12],
                },
            )
        return taken <= self._limit

    def give_back(self) -> None:
        """The code was right."""
        django_cache.cache.uncount(self._key)

    def used_up(self) -> bool:
        return django_cache.cache.get(self._key, 0) >= self._limit


def used_up_response(request: HttpRequest) -> ErrorResponse:
    return ErrorResponse(
        request,
        exception=ValidationError(USED_UP, code=USED_UP_CODE),
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )
