"""The forms app's throttles, built on ``core.api.throttling`` (its module
docstring says what each one does while Redis is unreachable)."""

from __future__ import annotations

from core.api.throttling import VisitorRateThrottle


class FormAnswerThrottle(VisitorRateThrottle):
    """How often one visitor may send a form, signed in or not, whatever the
    form. What all visitors together may send to one form is counted in the
    table (``forms.answering``)."""

    scope = "form_answer"
