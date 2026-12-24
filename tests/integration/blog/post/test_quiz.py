"""A post's quiz and what finishing it pays (django#1087)."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from blog.factories.post import BlogPostFactory
from blog.models.post import BlogPost
from blog.models.quiz import BlogQuizCompletion, BlogQuizQuestion
from blog.quiz import reward_quiz
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from tests.utils.concurrency import in_thread
from tests.utils.referrals import shopper
from tests.utils.staff import store_tenant
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)
from user.services.gdpr import anonymise_and_delete_user, compile_user_data

pytestmark = pytest.mark.django_db

POINTS = 15


@pytest.fixture
def paying_store():
    switch_store_settings(LOYALTY_ENABLED=True)
    set_store_setting_int("LOYALTY_QUIZ_POINTS", POINTS)
    set_store_setting_int("LOYALTY_QUIZ_DAILY_LIMIT", 1)


def _quiz_post(**fields) -> BlogPost:
    post = BlogPostFactory.create(
        is_published=fields.pop("is_published", True), **fields
    )
    question = BlogQuizQuestion(post=post, correct_option=2)
    question.set_current_language("el")
    question.question = "Ποιο;"
    question.option_1 = "Αυτό"
    question.option_2 = "Εκείνο"
    question.explanation = "Γιατί εκείνο."
    question.save()
    return post


def _finish(user, post: BlogPost):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client.post(
        reverse("blog-post-quiz-complete", kwargs={"pk": post.pk}),
        {"points": 1000, "correctAnswers": 5},
        format="json",
    )


def _paid(user) -> list[tuple[str, int]]:
    return list(
        PointsTransaction.objects.filter(user=user).values_list(
            "transaction_type", "points"
        )
    )


def _answer(response) -> tuple[int, dict]:
    return response.status_code, response.json()


def _refused(reason: str) -> tuple[int, dict]:
    return 200, {"points": 0, "reason": reason}


def test_the_post_carries_its_questions_with_the_answers():
    post = _quiz_post()
    question = post.quiz_questions.get()

    body = (
        APIClient()
        .get(reverse("blog-post-detail", kwargs={"pk": post.pk}))
        .json()
    )

    assert body["quiz"] == [
        {
            "id": question.pk,
            "correctOption": 2,
            "translations": {
                "el": {
                    "question": "Ποιο;",
                    "option1": "Αυτό",
                    "option2": "Εκείνο",
                    "option3": "",
                    "option4": "",
                    "explanation": "Γιατί εκείνο.",
                }
            },
        }
    ]
    listed = APIClient().get(reverse("blog-post-list")).json()["results"]
    assert "quiz" not in listed[0]


def test_finishing_pays_once(paying_store):
    user = shopper("reader@example.com")
    post = _quiz_post()

    assert _answer(_finish(user, post)) == (
        200,
        {"points": POINTS, "reason": None},
    )
    set_store_setting_int("LOYALTY_QUIZ_POINTS", 0)
    switch_store_settings(LOYALTY_ENABLED=False)
    assert _answer(_finish(user, post)) == _refused("already_completed")

    assert _paid(user) == [(TransactionType.BONUS, POINTS)]
    assert list(
        BlogQuizCompletion.objects.values_list("user", "post", "day", "points")
    ) == [(user.pk, post.pk, timezone.localdate(), POINTS)]


@pytest.mark.parametrize(
    ("setting", "reason"),
    [
        ("loyalty", "loyalty_off"),
        ("points", "no_points"),
        ("limit", "daily_limit"),
        ("email", "unverified_email"),
    ],
)
def test_a_refusal_records_nothing_so_a_later_finish_pays(
    paying_store, setting, reason
):
    post = _quiz_post()
    user = shopper("reader@example.com")
    if setting == "loyalty":
        switch_store_settings(LOYALTY_ENABLED=False)
    elif setting == "points":
        set_store_setting_int("LOYALTY_QUIZ_POINTS", 0)
    elif setting == "limit":
        set_store_setting_int("LOYALTY_QUIZ_DAILY_LIMIT", 0)
    else:
        user.emailaddress_set.update(verified=False)

    assert _answer(_finish(user, post)) == _refused(reason)
    assert _paid(user) == []
    assert not BlogQuizCompletion.objects.exists()

    switch_store_settings(LOYALTY_ENABLED=True)
    set_store_setting_int("LOYALTY_QUIZ_POINTS", POINTS)
    set_store_setting_int("LOYALTY_QUIZ_DAILY_LIMIT", 1)
    user.emailaddress_set.update(verified=True)
    assert _finish(user, post).json()["points"] == POINTS


def test_the_limit_is_by_the_stores_day_not_by_24_hours(paying_store):
    user = shopper("reader@example.com")
    first, second = _quiz_post(), _quiz_post()
    athens = ZoneInfo("Europe/Athens")
    late = datetime(2026, 6, 1, 23, 59, tzinfo=athens)

    with patch("django.utils.timezone.now", return_value=late):
        assert reward_quiz(first, user).points == POINTS
        assert reward_quiz(second, user).reason == "daily_limit"
    with patch(
        "django.utils.timezone.now",
        return_value=late + timedelta(minutes=2),
    ):
        assert reward_quiz(second, user).points == POINTS


def test_a_visitor_is_not_paid(paying_store):
    assert _finish(None, _quiz_post()).status_code == 401
    assert not PointsTransaction.objects.exists()


@pytest.mark.parametrize(
    "hidden",
    [
        {"is_published": False},
        {"published_at": timezone.now() + timedelta(days=1)},
    ],
)
def test_a_post_the_reader_cannot_see_has_no_quiz_to_finish(
    paying_store, hidden
):
    user = shopper("reader@example.com")

    assert _finish(user, _quiz_post(**hidden)).status_code == 404
    assert _paid(user) == []


def test_a_post_without_questions_has_no_quiz_to_finish(paying_store):
    user = shopper("reader@example.com")

    response = _finish(user, BlogPostFactory.create(is_published=True))

    assert (response.status_code, response.json()["code"]) == (
        404,
        "quiz_not_found",
    )


def test_a_store_without_the_blog_pays_nothing(paying_store):
    user = shopper("reader@example.com")
    post = _quiz_post()
    tenant = store_tenant("quiz_off", blog_enabled=False)

    with patch.object(connections[DEFAULT_DB_ALIAS], "tenant", tenant):
        assert _finish(user, post).status_code == 404

    assert _paid(user) == []


def test_the_reward_is_exported_and_goes_with_the_account(paying_store):
    user = shopper("reader@example.com")
    post = _quiz_post()
    _finish(user, post)

    [exported] = compile_user_data(user)["blog_quiz_rewards"]
    assert (exported["post_id"], exported["day"], exported["points"]) == (
        post.pk,
        timezone.localdate().isoformat(),
        POINTS,
    )

    anonymise_and_delete_user(user)

    assert not BlogQuizCompletion.objects.exists()
    assert not PointsTransaction.objects.exists()


def test_deleting_the_post_keeps_the_points(paying_store):
    user = shopper("reader@example.com")
    post = _quiz_post()
    _finish(user, post)

    post.delete()

    assert _paid(user) == [(TransactionType.BONUS, POINTS)]
    assert not BlogQuizCompletion.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("same_post", "reason"),
    [(True, "already_completed"), (False, "daily_limit")],
)
def test_two_finishes_at_once_pay_once(paying_store, same_post, reason):
    user = shopper("reader@example.com")
    first = _quiz_post()
    second = first if same_post else _quiz_post()
    failures: list[BaseException] = []
    answers: list = []

    with transaction.atomic():
        answers.append(reward_quiz(first, user))
        other = in_thread(
            lambda: answers.append(reward_quiz(second, user)), failures
        )
        assert other.blocked_within(10)
    other.finish(30)

    assert failures == []
    assert [(a.points, a.reason) for a in answers] == [
        (POINTS, None),
        (0, reason),
    ]
    assert _paid(user) == [(TransactionType.BONUS, POINTS)]
