"""The blog app's throttles, built on ``core.api.throttling`` (its module
docstring says what each one does while Redis is unreachable)."""

from __future__ import annotations

from core.api.throttling import UserIdRateThrottle


class QuizCompleteThrottle(UserIdRateThrottle):
    """Finishing a quiz, per account. What keeps it from paying twice or
    past the day's limit is in the database (``blog.quiz``), so it fails
    open."""

    scope = "blog_quiz"
