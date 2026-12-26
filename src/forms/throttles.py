"""The forms app's throttles, built on ``core.api.throttling`` (its module
docstring says what each one does while Redis is unreachable)."""

from __future__ import annotations

from contextlib import suppress

from rest_framework.request import Request
from rest_framework.views import APIView

from core.api.throttling import VisitorRateThrottle
from core.cache_backend import REDIS_UNAVAILABLE


class FormAnswerThrottle(VisitorRateThrottle):
    """How often one visitor may send a form, signed in or not, whatever the
    form: a burst. What all visitors together may send to one form is counted
    in the table (``forms.answering``)."""

    scope = "form_answer"


class FormAnswerHourThrottle(VisitorRateThrottle):
    """How many answers of one visitor are kept within an hour, well under what
    one form takes from everybody: a patient visitor cannot use that up.

    A request is only held to it. What uses it up is an answer that was kept
    (:meth:`count`): an office or a school shares one address, and a field to
    correct is no answer. Tries are bounded by ``FormAnswerThrottle``."""

    scope = "form_answer_hour"

    def throttle_success(self) -> bool:
        return True

    def count(self, request: Request, view: APIView) -> None:
        """Count one kept answer. It is kept whatever happens here, so a Redis
        that is away counts nothing."""
        key = self.get_cache_key(request, view)
        _most, duration = self.parse_rate(self.rate)
        if duration is None or key is None:
            return
        now = self.timer()
        with suppress(*REDIS_UNAVAILABLE):
            history = [
                kept
                for kept in self.cache.get(key, [])
                if kept > now - duration
            ]
            self.cache.set(key, [now, *history], duration)
