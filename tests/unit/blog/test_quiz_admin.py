"""A post's quiz is written on its admin page."""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from blog.factories.post import BlogPostFactory
from blog.models.quiz import BlogQuizQuestion
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import submit_change_page
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

QUESTION = {
    "question": "Which one?",
    "option_1": "This",
    "option_2": "That",
    "correct_option": "2",
}


@pytest.fixture
def client():
    client = Client()
    client.force_login(
        UserAccountFactory(is_staff=True, is_superuser=True, num_addresses=0),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    return client


def _url(post) -> str:
    return reverse("admin:blog_blogpost_change", args=[post.pk])


def _add(client, post, *questions: dict[str, str]):
    data = {"quiz_questions-TOTAL_FORMS": str(len(questions))}
    for index, question in enumerate(questions):
        data |= {
            f"quiz_questions-{index}-{name}": value
            for name, value in question.items()
        }
    return submit_change_page(client, _url(post), **data)


def _question_errors(response) -> dict:
    formset = response.context["inline_admin_formsets"][0].formset
    return dict(formset.forms[0].errors)


def test_questions_are_added_in_their_order(client):
    post = BlogPostFactory.create(is_published=True)

    response = _add(
        client, post, QUESTION, {**QUESTION, "question": "And this?"}
    )

    assert response.status_code == 302, response.context_data["errors"]
    assert [
        (q.safe_translation_getter("question", any_language=True), q.sort_order)
        for q in BlogQuizQuestion.objects.filter(post=post)
    ] == [("Which one?", 0), ("And this?", 1)]


@pytest.mark.parametrize(
    ("change", "errors"),
    [
        ({"option_2": ""}, {"option_2": ["This field is required."]}),
        (
            {"option_4": "Other"},
            {
                "__all__": [
                    "Fill the options in order, without leaving one empty."
                ]
            },
        ),
        (
            {"correct_option": "3"},
            {
                "correct_option": [
                    "The right answer must be an option of every language."
                ]
            },
        ),
    ],
)
def test_a_question_the_reader_could_not_answer_is_refused(
    client, change, errors
):
    post = BlogPostFactory.create(is_published=True)

    response = _add(client, post, {**QUESTION, **change})

    assert response.status_code == 200
    assert _question_errors(response) == errors
    assert not BlogQuizQuestion.objects.exists()


def _written_in(language: str) -> BlogQuizQuestion:
    question = BlogQuizQuestion(
        post=BlogPostFactory.create(is_published=True), correct_option=1
    )
    question.set_current_language(language)
    question.question = "Which one?"
    question.option_1 = "This"
    question.option_2 = "That"
    question.save()
    return question


@pytest.mark.parametrize(
    "written",
    [{**QUESTION, "option_3": "Third"}, {}],
    ids=["translated", "left-untranslated"],
)
def test_the_right_answer_is_an_option_of_the_other_languages_too(
    client, written
):
    question = _written_in("en")

    response = submit_change_page(
        client,
        _url(question.post) + "?language=el",
        inline_changes={**written, "correct_option": "3"},
    )

    assert response.status_code == 200
    assert _question_errors(response) == {
        "correct_option": [
            "The right answer must be an option of every language."
        ]
    }


def test_a_quiz_in_one_language_lets_the_post_be_saved_in_the_other(client):
    question = _written_in("el")

    response = submit_change_page(
        client,
        _url(question.post) + "?language=en",
        inline_changes={"correct_option": "2"},
        title="An English title",
    )

    assert response.status_code == 302, response.context_data["errors"]
    question.refresh_from_db()
    question.post.refresh_from_db()
    assert question.correct_option == 2
    assert list(
        question.translations.values_list("language_code", "question")
    ) == [("el", "Which one?")]
    assert question.post.translations.get(language_code="en").title == (
        "An English title"
    )


def test_a_translation_begun_is_finished(client):
    question = _written_in("el")

    response = submit_change_page(
        client,
        _url(question.post) + "?language=en",
        inline_changes={"question": "Which one?", "option_1": "This"},
    )

    assert response.status_code == 200
    assert _question_errors(response) == {
        "option_2": ["This field is required."]
    }


def test_no_more_than_five_questions(client):
    post = BlogPostFactory.create(is_published=True)

    response = _add(client, post, *[QUESTION] * 6)

    assert response.status_code == 200
    formset = response.context["inline_admin_formsets"][0].formset
    assert formset.non_form_errors() == ["Please submit at most 5 forms."]
    assert not BlogQuizQuestion.objects.exists()
