"""Who is stopped, and by whose answers: the table of ``docs/builder/forms.md``
("Budgets"). Each row fills some budgets to the brim and sends one answer."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from forms.factories import FormAnswerFactory
from forms.models import FormAnswer
from tests.integration.forms.conftest import PAGE, body, quote_page, send

pytestmark = pytest.mark.django_db

HERE = {"document_key": PAGE, "form_id": "form_1"}
ELSEWHERE = {"document_key": "page:other", "form_id": "form_9"}
SPAM = {"suspected_spam": True}
#: Older than the hour: it counts to what the store keeps, and to no hour.
OLD = {"created_at": timedelta(hours=2)}


@pytest.fixture
def budgets(settings):
    settings.FORM_ANSWERS_PER_FORM_PER_HOUR = 2
    settings.FORM_ANSWERS_MAX_KEPT = 4
    settings.FORM_ANSWERS_SPAM_PER_FORM_PER_HOUR = 1
    settings.FORM_ANSWERS_MAX_SPAM_KEPT = 3


def _fill(count: int, **fields) -> None:
    age = fields.pop("created_at", timedelta())
    for _each in range(count):
        answer = FormAnswerFactory(**fields)
        FormAnswer.objects.filter(pk=answer.pk).update(
            created_at=timezone.now() - age
        )


@pytest.mark.parametrize(
    ("full", "sends", "status", "code"),
    [
        pytest.param([], "answer", 201, None, id="nothing is full"),
        pytest.param([], "spam", 201, None, id="nothing is full, spam"),
        pytest.param(
            [(2, HERE)], "answer", 429, "throttled", id="the form's hour"
        ),
        pytest.param(
            [(2, HERE)], "spam", 201, None, id="the form's hour, spam"
        ),
        pytest.param(
            [(1, HERE | SPAM)], "answer", 201, None, id="the hour of its spam"
        ),
        pytest.param(
            [(1, HERE | SPAM)],
            "spam",
            429,
            "throttled",
            id="the hour of its spam, spam",
        ),
        pytest.param(
            [(2, ELSEWHERE)], "answer", 201, None, id="another form's hour"
        ),
        pytest.param(
            [(2, HERE | OLD)], "answer", 201, None, id="the hour before"
        ),
        pytest.param(
            [(4, ELSEWHERE | OLD)],
            "answer",
            503,
            "form_answers_full",
            id="what the store keeps",
        ),
        pytest.param(
            [(4, ELSEWHERE | OLD)],
            "spam",
            201,
            None,
            id="what the store keeps, spam",
        ),
        pytest.param(
            [(3, ELSEWHERE | OLD | SPAM)],
            "answer",
            201,
            None,
            id="what it keeps of spam",
        ),
        pytest.param(
            [(3, ELSEWHERE | OLD | SPAM)],
            "spam",
            503,
            "form_answers_full",
            id="what it keeps of spam, spam",
        ),
    ],
)
def test_one_kind_never_uses_up_the_others_budget(
    budgets, release, full, sends, status, code
):
    version = release(quote_page())
    for count, fields in full:
        _fill(count, **fields)
    before = FormAnswer.objects.count()

    response = send(body(version, trap="x" if sends == "spam" else ""))

    assert response.status_code == status, response.json()
    assert response.json().get("code") == code
    assert FormAnswer.objects.count() == before + (status == 201)


def test_the_wait_is_until_the_oldest_of_the_hour_passes(budgets, release):
    version = release(quote_page())
    _fill(2, **HERE, created_at=timedelta(minutes=20))

    response = send(body(version))

    assert 39 * 60 < int(response["Retry-After"]) <= 40 * 60


@pytest.mark.parametrize(
    ("throttle", "rate"),
    [("FormAnswerThrottle", "1/minute"), ("FormAnswerHourThrottle", "1/hour")],
)
def test_one_visitor_stops_themselves_and_nobody_else(
    release, monkeypatch, throttle, rate
):
    monkeypatch.setattr(f"forms.throttles.{throttle}.rate", rate, raising=False)
    version = release(quote_page())
    other = APIClient(REMOTE_ADDR="203.0.113.9")

    assert send(body(version)).status_code == 201
    assert send(body(version)).status_code == 429
    assert send(body(version), other).status_code == 201


def test_only_an_answer_that_is_kept_uses_up_the_visitors_hour(
    release, monkeypatch
):
    """A school behind one address: a field to correct and a double press
    are no answers."""
    monkeypatch.setattr(
        "forms.throttles.FormAnswerHourThrottle.rate", "2/hour", raising=False
    )
    version = release(quote_page())
    twice = body(version)

    for _each in range(4):
        assert send(body(version, values={})).status_code == 400
    assert [send(twice).status_code for _each in range(3)] == [201] * 3
    assert send(body(version)).status_code == 201

    assert send(body(version)).status_code == 429
    assert FormAnswer.objects.count() == 2
