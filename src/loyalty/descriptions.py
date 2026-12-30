"""What a points transaction says it is for.

A row stores its description in English, whoever's language the task that
wrote it ran in, and :func:`localized` gives a reader the same sentence in
theirs. The stored text is matched against the sentences written here, so a
row reads right however old it is. A sentence that changes keeps its old form
in the list while rows hold it.
"""

from __future__ import annotations

import re

from django.utils.translation import gettext, gettext_noop

EARNED = gettext_noop("Points earned for %(product)s x%(quantity)s")
EARNED_REVERSED = gettext_noop("Points reversed for order #%(order)s")
SPENT = gettext_noop(
    "Redeemed %(points)s points for %(discount)s %(currency)s discount"
)
SPENT_RESTORED = gettext_noop("Redeemed points restored for order #%(order)s")
#: ``PointsTransactionQuerySet.get_expirable_transactions`` finds the rows
#: already expired by this text.
EXPIRED = gettext_noop("Points expired from transaction %(transaction)s")
NEW_CUSTOMER = gettext_noop("New customer bonus")
NEW_CUSTOMER_REVERSED = gettext_noop(
    "New customer bonus reversed for order #%(order)s"
)
STREAK_REWARD = gettext_noop("Daily reading reward")
QUIZ_REWARD = gettext_noop("Quiz reward")
REFERRAL_REWARD = gettext_noop("Referral reward")
REFERRAL_REWARD_TAKEN_BACK = gettext_noop("Referral reward taken back")
REFERRAL_WELCOME = gettext_noop("Referral welcome reward")
REFERRAL_WELCOME_TAKEN_BACK = gettext_noop("Referral welcome reward taken back")

_SENTENCES = (
    EARNED,
    EARNED_REVERSED,
    SPENT,
    SPENT_RESTORED,
    EXPIRED,
    NEW_CUSTOMER,
    NEW_CUSTOMER_REVERSED,
    STREAK_REWARD,
    QUIZ_REWARD,
    REFERRAL_REWARD,
    REFERRAL_REWARD_TAKEN_BACK,
    REFERRAL_WELCOME,
    REFERRAL_WELCOME_TAKEN_BACK,
)
_VALUE = re.compile(r"%\((\w+)\)s")


def _pattern(sentence: str) -> re.Pattern[str]:
    """*sentence* with a named group where each value goes."""
    parts = _VALUE.split(sentence)
    return re.compile(
        "".join(
            f"(?P<{part}>.+)" if index % 2 else re.escape(part)
            for index, part in enumerate(parts)
        ),
        re.DOTALL,
    )


_PATTERNS = tuple((_pattern(sentence), sentence) for sentence in _SENTENCES)


def localized(description: str) -> str:
    """*description* in the active language, or as it is when it is none of
    the sentences written here."""
    for pattern, sentence in _PATTERNS:
        if match := pattern.fullmatch(description):
            return gettext(sentence) % match.groupdict()
    return description
