"""A customer's answers to the forms of a store's pages, for their data export
and their erasure (``user.services.gdpr``). Both read :func:`_answers_of`, so
what is given and what is erased are the same rows."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db.models import Q, QuerySet

from forms.models import FormAnswer
lazy from user.models.account import UserAccount


def _answers_of(
    user: UserAccount, verified_emails: Iterable[str]
) -> QuerySet[FormAnswer]:
    """What *user* sent signed in, and what somebody who was not signed in sent
    with one of *user*'s verified addresses in the form's email field."""
    subject = Q(user=user)
    for email in verified_emails:
        subject |= Q(user__isnull=True, email__same_mailbox=email)
    return FormAnswer.objects.filter(subject)


def export_answers(
    user: UserAccount, verified_emails: Iterable[str]
) -> list[dict[str, Any]]:
    return [
        {
            "id": answer.id,
            "form": answer.form_name,
            "purpose": answer.purpose,
            "page": answer.path,
            "language": answer.locale,
            "answers": [
                {"question": each["label"], "answer": each["value"]}
                for each in answer.answers
            ],
            "created_at": answer.created_at.isoformat(),
        }
        for answer in _answers_of(user, verified_emails)
    ]


def erase_answers(user: UserAccount, verified_emails: Iterable[str]) -> int:
    """Delete them. A plain delete of the account only takes the link to it off
    an answer, which may still name the person: the erasure owes the rows."""
    return _answers_of(user, verified_emails).delete()[0]
