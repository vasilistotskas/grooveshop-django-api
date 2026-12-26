"""Two answers on their way at the same moment, each on its own connection."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest
from django.db import transaction

from builder.factories import (
    BuilderDocumentFactory,
    BuilderReleaseFactory,
    BuilderVersionFactory,
)
from forms.answering import Submission, take
from forms.errors import AnswersFull
from forms.models import FormAnswer
from tests.integration.forms.conftest import ANSWERS, PAGE, quote_page
from tests.utils.concurrency import in_thread

pytestmark = pytest.mark.django_db(transaction=True)

#: Seconds the second answer has to reach the first one's lock, and to end.
WAIT = 20


@pytest.fixture
def submission():
    version = BuilderVersionFactory(
        document=BuilderDocumentFactory(key=PAGE), data=quote_page()
    )
    BuilderReleaseFactory(versions={PAGE: version.pk})
    return Submission(
        answer_id=uuid.uuid4(),
        document=PAGE,
        version=version.number,
        form="form_1",
        locale="el",
        path="/quote",
        values=ANSWERS,
        trapped=False,
    )


def _second_while_the_first_commits(
    first: Submission, second: Submission
) -> list[BaseException]:
    """What *second* raises when it arrives before *first* has committed."""
    failures: list[BaseException] = []
    with transaction.atomic():
        take(first, None)
        waiting = in_thread(lambda: take(second, None), failures)
        assert waiting.blocked_within(WAIT), failures
    waiting.finish(WAIT)
    return failures


def test_a_double_press_is_one_answer(submission):
    failures = _second_while_the_first_commits(submission, submission)

    assert failures == []
    assert FormAnswer.objects.count() == 1


def test_the_last_free_place_goes_to_one(submission, settings):
    settings.FORM_ANSWERS_MAX_KEPT = 1
    another = replace(submission, answer_id=uuid.uuid4())

    failures = _second_while_the_first_commits(submission, another)

    assert [type(failure) for failure in failures] == [AnswersFull]
    assert FormAnswer.objects.count() == 1
