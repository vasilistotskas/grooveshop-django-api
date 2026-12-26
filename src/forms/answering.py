"""Taking an answer: the only writer of :class:`forms.models.FormAnswer`.

The form is read from the page as it was RELEASED, in the version the answer
names, never from what the browser says about it. A store that publishes its
page again while a visitor is typing does not lose the answer: the version the
visitor was shown is checked for ``FORM_ANSWER_OLD_VERSION_HOURS`` after it was
replaced, and refused after that. A form the store switches off stops at once,
whatever version is open: that is its brake.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from django import db
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework.exceptions import ErrorDetail, Throttled, ValidationError

from builder import published
from builder.forms import Form, find_form, is_switched_off
from core.cache_backend import BurstLogger
from forms import values
from forms.display import search_text
from forms.errors import (
    AnswersFull,
    AnswerTooLarge,
    FormChanged,
    FormClosed,
    FormNotFound,
)
from forms.models import FormAnswer, FormAnswersNotice, NoticeLevel
from forms.tasks import (
    send_form_answer_email,
    send_form_answers_place,
)
from tenant import celery as tenant_celery
lazy from user.models.account import UserAccount

logger = logging.getLogger(__name__)

_form_flooded = BurstLogger(
    "Form %s of %s took %s answers within the hour and takes no more "
    "(suspected spam: %s; %s similar refusal(s) suppressed in the last %ss)",
    target=logger,
)
_store_full = BurstLogger(
    "Store %s keeps %s form answers and takes no more (suspected spam: %s; "
    "%s similar refusal(s) suppressed in the last %ss)",
    level=logging.ERROR,
    target=logger,
)

#: More links than this in one answer are what spam looks like.
MOST_LINKS = 3
#: The window ``FORM_ANSWERS_PER_FORM_PER_HOUR`` counts over.
_HOUR = timedelta(hours=1)
#: How long a store is not told the same again of its place for answers.
_NOTICE_REST = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class Submission:
    """What the storefront sent, its shape checked and nothing else."""

    answer_id: UUID
    document: str
    version: int
    form: str
    locale: str
    path: str
    values: Mapping[str, Any]
    #: The field no visitor sees was filled in.
    trapped: bool


def take(submission: Submission, user: UserAccount | None) -> bool:
    """Check *submission* and keep it, or raise why not. One that is kept
    already is taken again without a second row (``False``): the visitor
    pressed twice, or the storefront never heard the first answer."""
    if _is_kept(submission):
        return False
    form = _released_form(submission)
    answers = _checked(form, submission.values)
    size = len(json.dumps(answers, ensure_ascii=False).encode())
    if size > settings.FORM_ANSWER_MAX_BYTES:
        raise AnswerTooLarge()
    try:
        return _keep(submission, form, answers, user)
    except AnswersFull as refusal:
        # Its transaction is gone, and the store may still have to be told.
        if not refusal.suspected_spam:
            with transaction.atomic():
                _lock_answers()
                kept = FormAnswer.objects.filter(suspected_spam=False).count()
                _tell_of_the_place(kept, before=kept)
        raise


def _keep(
    submission: Submission,
    form: Form,
    answers: list[dict[str, Any]],
    user: UserAccount | None,
) -> bool:
    suspected_spam = submission.trapped or _has_many_links(answers)
    email = _email_of(form, answers)
    with transaction.atomic():
        _lock_answers()
        # The first press may have committed while this one waited.
        if _is_kept(submission):
            return False
        kept = _refuse_a_flood(submission, suspected_spam=suspected_spam)
        emails_left = 0 if suspected_spam else _emails_left()
        answer = FormAnswer.objects.create(
            answer_id=submission.answer_id,
            document_key=submission.document,
            version_number=submission.version,
            form_id=form.id,
            form_name=form.name,
            purpose=form.purpose,
            locale=submission.locale,
            path=submission.path,
            answers=answers,
            search_text=search_text(
                form_name=form.name,
                path=submission.path,
                email=email,
                answers=answers,
            ),
            email=email,
            user=user,
            suspected_spam=suspected_spam,
            emailed=emails_left > 0,
        )
        if answer.emailed:
            tenant_celery.dispatch_on_commit(
                send_form_answer_email, [answer.pk, emails_left == 1]
            )
        if not suspected_spam:
            _tell_of_the_place(kept + 1, before=kept)
    return True


def _is_kept(submission: Submission) -> bool:
    return FormAnswer.objects.filter(answer_id=submission.answer_id).exists()


def _released_form(submission: Submission) -> Form:
    released = published.released_document(
        submission.document, submission.version, submission.locale
    )
    form = (
        find_form(released.document, submission.form)
        if released is not None
        else None
    )
    if released is None or form is None:
        raise FormNotFound()
    if form.closed or is_switched_off(released.now, submission.form):
        raise FormClosed()
    oldest = timezone.now() - timedelta(
        hours=settings.FORM_ANSWER_OLD_VERSION_HOURS
    )
    if released.replaced_at is not None and released.replaced_at < oldest:
        raise FormChanged()
    return form


def _checked(form: Form, sent: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The answer to every field of *form*, one left empty included, or a
    ``ValidationError`` that names each field that refuses its own by id."""
    refused: dict[str, list[ErrorDetail]] = {
        field_id: [
            ErrorDetail(_("The form has no such field."), code="unknown_field")
        ]
        for field_id in sent.keys() - {field.id for field in form.fields}
    }
    answers = []
    for field in form.fields:
        try:
            value = values.check(field, sent.get(field.id))
        except values.Refused as refusal:
            refused[field.id] = [
                ErrorDetail(refusal.message, code=refusal.code)
            ]
            continue
        answers.append(
            {
                "id": field.id,
                "type": field.type,
                "label": field.label,
                "value": value,
            }
        )
    if refused:
        errors = {"values": refused}
        raise ValidationError(errors)
    return answers


def _lock_answers() -> None:
    """One answer of a store is counted and kept at a time, until the
    transaction ends: the limits below are exact, and a form sent twice at
    once is kept once."""
    with db.connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"form_answers:{db.connection.schema_name}"],
        )


def _tell_of_the_place(kept: int, *, before: int) -> None:
    """Tell the store's team that its place for answers fills up, or is full:
    *kept* now, *before* this answer. Called under the lock, which makes the
    claim of a notice atomic.

    A level is due each time the count passes its mark after having been below
    it, and is told at most once in ``_NOTICE_REST``: a store that deletes one
    and gets one passes it over and over. One that is due meanwhile stays due,
    and goes with the first answer or refusal after that."""
    level, mark = NoticeLevel.FULL, settings.FORM_ANSWERS_MAX_KEPT
    if kept < mark:
        level = NoticeLevel.NEARLY_FULL
        mark = math.ceil(mark * settings.FORM_ANSWERS_NOTICE_AT_PERCENT / 100)
    if kept < mark:
        return
    notice, _created = FormAnswersNotice.objects.get_or_create(level=level)
    if before < mark:
        notice.due = True
    now = timezone.now()
    if notice.due and (
        notice.told_at is None or notice.told_at <= now - _NOTICE_REST
    ):
        notice.due, notice.told_at = False, now
        tenant_celery.dispatch_on_commit(
            send_form_answers_place, [level.value, kept]
        )
    notice.save()


def _refuse_a_flood(submission: Submission, *, suspected_spam: bool) -> int:
    """What a visitor's own budgets (``forms.throttles``) cannot stop: many
    visitors, or one with many addresses. Suspected spam has budgets of its
    own, so it never takes the place of an answer someone meant. Gives how many
    of its kind the store keeps."""
    per_hour, most_kept = (
        (
            settings.FORM_ANSWERS_SPAM_PER_FORM_PER_HOUR,
            settings.FORM_ANSWERS_MAX_SPAM_KEPT,
        )
        if suspected_spam
        else (
            settings.FORM_ANSWERS_PER_FORM_PER_HOUR,
            settings.FORM_ANSWERS_MAX_KEPT,
        )
    )
    now = timezone.now()
    kept = FormAnswer.objects.filter(suspected_spam=suspected_spam)
    recent = kept.filter(
        document_key=submission.document,
        form_id=submission.form,
        created_at__gt=now - _HOUR,
    ).order_by("created_at")
    if recent.count() >= per_hour:
        _form_flooded.report(
            submission.form, submission.document, per_hour, suspected_spam
        )
        oldest = recent.values_list("created_at", flat=True)[0]
        raise Throttled(wait=(oldest + _HOUR - now).total_seconds())
    count = kept.count()
    if count >= most_kept:
        _store_full.report(db.connection.schema_name, most_kept, suspected_spam)
        raise AnswersFull(suspected_spam=suspected_spam)
    return count


def _emails_left() -> int:
    """How many emails about answers the store may still get within the hour,
    the one about this answer included: a flood fills the list, not the
    store's inbox."""
    emailed = FormAnswer.objects.filter(
        emailed=True, created_at__gt=timezone.now() - _HOUR
    ).count()
    return max(0, settings.FORM_ANSWER_EMAILS_PER_HOUR - emailed)


def _email_of(form: Form, answers: list[dict[str, Any]]) -> str:
    """The visitor's address: what the form's first email field holds."""
    asked = {
        field.id
        for field in form.fields
        if field.type == "input" and field.settings.get("type") == "email"
    }
    return next(
        (
            answer["value"]
            for answer in answers
            if answer["id"] in asked and answer["value"]
        ),
        "",
    )


def _has_many_links(answers: list[dict[str, Any]]) -> bool:
    return (
        sum(
            text.count("://")
            for answer in answers
            for text in _texts(answer["value"])
        )
        > MOST_LINKS
    )


def _texts(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return value if isinstance(value, list) else []
