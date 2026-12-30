"""``POST /api/v1/forms/answers``: what a visitor sent, held to the form as it
was published."""

from __future__ import annotations

import json
import sys
import uuid
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from builder.errors import DocumentInvalid
from builder.models import BuilderDocument, BuilderRelease
from builder.services.drafts import create_checkpoint, save_draft
from builder.services.publishing import publish_version
from forms.models import FormAnswer
from tests.integration.forms.conftest import (
    ANSWERS,
    PAGE,
    body,
    quote_form,
    quote_page,
    send,
)
from tests.utils.builder import document
from tests.utils.builder_forms import form, form_page, node
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def kept() -> FormAnswer:
    return FormAnswer.objects.get()


def nothing_kept() -> bool:
    return not FormAnswer.objects.exists()


def replaced(hours: float) -> None:
    """The current release went out *hours* ago."""
    current = BuilderRelease.objects.order_by("-number")[:1]
    BuilderRelease.objects.filter(pk__in=current.values("pk")).update(
        published_at=timezone.now() - timedelta(hours=hours)
    )


class TestAnAnswerIsKept:
    def test_as_the_visitor_was_asked(self, release):
        version = release(quote_page())
        payload = body(version)

        response = send(payload)

        assert response.status_code == 201
        assert response.json() == {"answerId": payload["answerId"]}
        answer = kept()
        assert answer.answers == [
            {
                "id": "full_name",
                "type": "input",
                "label": "Your name",
                "value": "Maria P.",
            },
            {
                "id": "eMail",
                "type": "input",
                "label": "Email",
                "value": "maria@example.com",
            },
            {
                "id": "topic",
                "type": "select",
                "label": "What is it about?",
                "value": "A repair",
            },
            {
                "id": "news",
                "type": "checkbox",
                "label": "Call me",
                "value": True,
            },
        ]
        assert str(answer.answer_id) == payload["answerId"]
        assert (
            answer.document_key,
            answer.version_number,
            answer.form_id,
            answer.form_name,
            answer.purpose,
            answer.locale,
            answer.path,
            answer.email,
            answer.user,
            answer.suspected_spam,
        ) == (
            PAGE,
            version,
            "form_1",
            "Quote request",
            "To answer you.",
            "el",
            "/quote",
            "maria@example.com",
            None,
            False,
        )

    def test_a_question_left_empty_is_kept_as_one(self, release):
        version = release(quote_page())

        response = send(body(version, values={"full_name": "Maria"}))

        assert response.status_code == 201
        assert [each["value"] for each in kept().answers] == [
            "Maria",
            None,
            None,
            False,
        ]
        assert kept().email == ""

    def test_in_the_language_the_visitor_read(self, release):
        version = release(
            quote_page(),
            i18n={
                "en": {
                    "full_name": {"/label": "Your full name"},
                    "topic_b": {"/label": "Something to fix"},
                    "form_1": {"/purpose": "So that we can reply."},
                }
            },
        )

        assert send(body(version, locale="en")).status_code == 201

        answer = kept()
        assert [each["label"] for each in answer.answers] == [
            "Your full name",
            "Email",
            "What is it about?",
            "Call me",
        ]
        assert answer.answers[2]["value"] == "Something to fix"
        assert (answer.locale, answer.purpose) == (
            "en",
            "So that we can reply.",
        )

    def test_with_the_customer_who_is_signed_in(self, release):
        version = release(quote_page())
        customer = UserAccountFactory()
        client = APIClient()
        client.force_authenticate(user=customer)

        assert send(body(version), client).status_code == 201

        assert kept().user == customer

    def test_a_form_on_a_fixed_page_is_answered_too(self, release):
        version = release(quote_page(), key="template:home")

        response = send(body(version, document="template:home"))

        assert response.status_code == 201


class TestAFormSentTwice:
    def test_is_kept_once_and_answered_the_same(self, release):
        payload = body(release(quote_page()))

        first, second = send(payload), send(payload)

        assert (first.status_code, second.status_code) == (201, 201)
        assert first.json() == second.json()
        assert FormAnswer.objects.count() == 1

    def test_is_answered_even_when_the_form_is_gone_by_then(self, release):
        payload = body(release(quote_page()))
        send(payload)
        release(document())
        replaced(hours=100)

        assert send(payload).status_code == 201
        assert FormAnswer.objects.count() == 1

    def test_two_answers_of_one_visitor_are_two(self, release):
        version = release(quote_page())

        send(body(version))
        send(body(version))

        assert FormAnswer.objects.count() == 2


class TestWhatAFieldRefuses:
    def test_is_named_by_the_fields_own_id(self, release):
        version = release(quote_page())

        response = send(
            body(
                version,
                values={
                    "eMail": "nobody",
                    "topic": "A repair",
                    "extra_field": "x",
                },
            )
        )

        assert response.status_code == 400
        assert {
            field: [each["code"] for each in errors]
            for field, errors in response.json()["fields"]["values"].items()
        } == {
            "full_name": ["required"],
            "eMail": ["invalid"],
            "topic": ["invalid_choice"],
            "extra_field": ["unknown_field"],
        }
        assert response.json()["values"].keys() == {
            "full_name",
            "eMail",
            "topic",
            "extra_field",
        }
        assert nothing_kept()

    def test_what_the_browser_says_of_the_form_changes_nothing(self, release):
        version = release(quote_page())

        response = send(body(version, values={}) | {"required": False})

        assert response.status_code == 400
        assert response.json()["code"] == "required"

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("answerId", "1"),
            ("version", 0),
            ("version", 2**31),
            ("form", "a b"),
            ("path", "https://example.com/"),
            ("path", "//example.com"),
            ("path", "/quote?key=1"),
            ("path", "/" + "a" * 500),
            *(("path", f"/a{chr(code)}b") for code in (0, 9, 11, 28, 31, 127)),
            ("values", []),
            ("values", {str(n): "x" for n in range(501)}),
            ("values", {"full name": "x"}),
            ("values", {"": "x"}),
            ("trap", None),
        ],
    )
    def test_the_envelope_has_one_shape(self, release, name, value):
        version = release(quote_page())

        response = send(body(version) | {name: value})

        assert response.status_code == 400
        assert name in response.json()["fields"]
        assert nothing_kept()

    def test_an_answer_that_is_too_long_as_a_whole(self, release, settings):
        settings.FORM_ANSWER_MAX_BYTES = 200
        version = release(quote_page())

        response = send(body(version))

        assert response.status_code == 413
        assert response.json()["code"] == "answer_too_large"
        assert nothing_kept()


class TestWhichFormIsAnswered:
    @pytest.mark.parametrize(
        "changes",
        [
            {"document": "page:other"},
            {"document": "nonsense"},
            {"version": 99},
            {"form": "free_1"},
            {"form": "form_2"},
        ],
    )
    def test_one_nobody_was_shown_does_not_exist(self, release, changes):
        version = release(quote_page())

        response = send(body(version) | changes)

        assert response.status_code == 404
        assert response.json()["code"] == "form_not_found"
        assert nothing_kept()

    def test_a_form_that_changed_while_it_was_open_takes_the_answer(
        self, release
    ):
        """Checked against the form the visitor saw, not the new one."""
        opened = release(quote_page())
        release(form_page(form({"other": node("input", label="Other")})))
        replaced(hours=23)

        assert send(body(opened)).status_code == 201
        assert kept().version_number == opened

    def test_a_form_that_changed_long_ago_does_not(self, release):
        opened = release(quote_page())
        release(document())
        replaced(hours=25)

        response = send(body(opened))

        assert response.status_code == 409
        assert response.json()["code"] == "form_changed"
        assert nothing_kept()

    def test_a_version_that_stays_published_never_ages(self, release):
        """Another page's release does not replace this one."""
        version = release(quote_page())
        replaced(hours=1000)
        release(document(), key="page:other")
        replaced(hours=900)

        assert send(body(version)).status_code == 201

    def test_a_form_the_store_closed(self, release):
        version = release(quote_page(disabled=True))

        response = send(body(version))

        assert response.status_code == 409
        assert response.json()["code"] == "form_closed"
        assert nothing_kept()

    @pytest.mark.parametrize("how", ["disabled", "hidden"])
    def test_a_form_switched_off_now_stops_old_pages_too(self, release, how):
        opened = release(quote_page())
        now = quote_page(disabled=how == "disabled")
        if how == "hidden":
            form_now = now["sections"]["free_1"]["blocks"]["form_1"]
            form_now["disabled"] = True
        release(now)

        response = send(body(opened))

        assert response.status_code == 409
        assert response.json()["code"] == "form_closed"
        assert nothing_kept()

    def test_a_form_switched_on_again_takes_answers(self, release):
        """The version that was off stays off; the one now does not."""
        off = release(quote_page(disabled=True))
        on = release(quote_page())

        assert send(body(off)).status_code == 409
        assert send(body(on)).status_code == 201

    def test_the_draft_is_never_read(self, release):
        version = release(quote_page())
        stored = BuilderDocument.objects.get(key=PAGE)
        stored.draft = document()
        stored.save(update_fields=["draft"])

        assert send(body(version)).status_code == 201


class TestSpam:
    def test_a_filled_trap_is_kept_as_suspected_spam(self, release):
        version = release(quote_page())

        response = send(body(version, trap="http://spam.example"))

        assert response.status_code == 201
        assert kept().suspected_spam is True

    @pytest.mark.parametrize(("links", "suspected"), [(3, False), (4, True)])
    def test_many_links_are_suspected(self, release, links, suspected):
        version = release(quote_page())
        text = " ".join(["https://a.example"] * links)

        send(body(version, values={"full_name": text}))

        assert kept().suspected_spam is suspected


class TestTheBody:
    def test_is_json_alone(self, release):
        version = release(quote_page())

        response = APIClient().post(
            reverse("form-answers"),
            {"document": PAGE, "version": version},
            format="multipart",
        )

        assert response.status_code == 415

    @pytest.mark.parametrize(
        "values",
        [
            {"full_name": chr(0xD800)},
            {"full_name": "x", chr(0xD800): "x"},
            {"full_name": 10**400},
            {"full_name": 10**5000},
        ],
        ids=["half a character", "in an id", "400 digits", "5000 digits"],
    )
    def test_what_no_text_or_number_is_is_a_refusal_not_an_error(
        self, release, values
    ):
        version = release(quote_page())
        # ``json`` writes no number of 5,000 digits.
        limit = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(0)
        raw = json.dumps(body(version, values=values))
        sys.set_int_max_str_digits(limit)

        response = APIClient().post(
            reverse("form-answers"), raw, content_type="application/json"
        )

        assert response.status_code == 400
        assert nothing_kept()

    def test_more_than_an_answer_needs_is_not_read(self, release, settings):
        settings.FORM_ANSWER_MAX_BYTES = 1000
        version = release(quote_page())

        response = send(body(version, values={"full_name": "a" * 2000}))

        assert response.status_code == 413
        assert response.json()["code"] == "answer_too_large"

    def test_greek_letters_count_as_what_they_take(self, release, settings):
        """Two bytes each, not the six of ``\\u03b1``."""
        settings.FORM_ANSWER_MAX_BYTES = 1400
        version = release(quote_page())

        response = send(body(version, values={"full_name": "α" * 450}))

        assert response.status_code == 201


def test_the_page_a_visitor_reads_names_what_an_answer_needs(release):
    """The public read gives ``document``, ``version`` and the ids."""
    release(quote_page())
    page = (
        APIClient()
        .get(reverse("builder:published", kwargs={"page_key": "quote"}))
        .json()["page"]
    )
    (section,) = page["sections"].values()
    ((form_id, form_node),) = section["blocks"].items()

    response = send(
        body(
            page["version"],
            answerId=str(uuid.uuid4()),
            document=page["key"],
            form=form_id,
            values=dict(zip(form_node["blockOrder"], ANSWERS.values())),
        )
    )

    assert response.status_code == 201


def test_a_page_with_an_unfinished_form_is_saved_and_not_published(release):
    """The draft saves: the store is still writing it."""
    unfinished = form_page(quote_form(purpose=""))

    with pytest.raises(DocumentInvalid) as refused:
        release(unfinished)

    assert [(issue.document, issue.code) for issue in refused.value.issues] == [
        (PAGE, "form_purpose_missing")
    ]
    assert BuilderDocument.objects.get(key=PAGE).draft == unfinished
    assert not BuilderRelease.objects.exists()


def test_a_named_save_with_an_unfinished_form_cannot_be_released(
    release, owner
):
    release(quote_page())
    save_draft(
        owner,
        key=PAGE,
        draft=form_page(quote_form(name="")),
        i18n={},
        expected_revision=1,
    )
    named = create_checkpoint(owner, key=PAGE)

    with pytest.raises(DocumentInvalid) as refused:
        publish_version(owner, key=PAGE, number=named.number)

    assert [(issue.document, issue.code) for issue in refused.value.issues] == [
        (PAGE, "form_name_missing")
    ]
    assert send(body(named.number)).status_code == 404
