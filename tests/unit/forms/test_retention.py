"""Answers go when the store's own period says so."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from extra_settings.models import Setting

from forms.factories import FormAnswerFactory
from forms.models import FormAnswer
from forms.tasks import purge_expired_form_answers

pytestmark = pytest.mark.django_db


def _set_days(days: int) -> None:
    Setting.objects.update_or_create(
        name="FORM_ANSWERS_RETENTION_DAYS",
        defaults={"value_type": Setting.TYPE_INT, "value_int": days},
    )


def _aged(days: int, **fields) -> FormAnswer:
    answer = FormAnswerFactory(**fields)
    # ``auto_now_add`` ignores what the factory was given.
    FormAnswer.objects.filter(pk=answer.pk).update(
        created_at=timezone.now() - timedelta(days=days)
    )
    return answer


def _left() -> set[int]:
    return set(FormAnswer.objects.values_list("pk", flat=True))


def test_an_answer_past_the_period_is_deleted_handled_or_not():
    _set_days(30)
    _aged(31)
    _aged(31, handled_at=timezone.now())
    kept = _aged(29)

    assert purge_expired_form_answers.run() == 2
    assert _left() == {kept.pk}


def test_a_store_that_chose_nothing_keeps_a_year():
    Setting.objects.filter(name="FORM_ANSWERS_RETENTION_DAYS").delete()
    _aged(366)
    kept = _aged(364)

    assert purge_expired_form_answers.run() == 1
    assert _left() == {kept.pk}


@pytest.mark.parametrize("days", [365, 0])
def test_suspected_spam_goes_after_a_month_unless_it_was_handled(days):
    """In a store that keeps answers for ever too."""
    _set_days(days)
    _aged(31, suspected_spam=True)
    handled = _aged(31, suspected_spam=True, handled_at=timezone.now())
    recent = _aged(29, suspected_spam=True)
    meant = _aged(31)

    assert purge_expired_form_answers.run() == 1
    assert _left() == {handled.pk, recent.pk, meant.pk}


def test_zero_keeps_them():
    _set_days(0)
    kept = _aged(5000)

    assert purge_expired_form_answers.run() == 0
    assert _left() == {kept.pk}
