"""A customer's answers are in their export and go with their account."""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from django.utils import timezone

from forms.factories import FormAnswerFactory
from forms.models import FormAnswer
from user.factories.account import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user, compile_user_data

pytestmark = pytest.mark.django_db


@pytest.fixture
def customer():
    user = UserAccountFactory()
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(
        user=user, email="me@example.com", verified=True, primary=True
    )
    return user


@pytest.fixture
def answers(customer):
    """The customer's two answers, then three that are not theirs."""
    unproven = UserAccountFactory()
    EmailAddress.objects.create(
        user=customer, email="unproven@example.com", verified=False
    )
    return (
        FormAnswerFactory(user=customer),
        FormAnswerFactory(email="ME@example.com"),
        FormAnswerFactory(email="stranger@example.com"),
        FormAnswerFactory(email="unproven@example.com"),
        FormAnswerFactory(user=unproven, email="me@example.com"),
    )


def test_the_export_gives_each_question_as_it_was_asked(customer, answers):
    signed_in, by_address, *_others = answers

    exported = compile_user_data(customer)["form_answers"]

    assert {each["id"] for each in exported} == {signed_in.pk, by_address.pk}
    (one,) = [each for each in exported if each["id"] == by_address.pk]
    assert one == {
        "id": by_address.pk,
        "form": "Quote request",
        "purpose": "To answer you.",
        "page": "/quote",
        "language": "el",
        "answers": [
            {"question": "Your name", "answer": "Maria P."},
            {"question": "Email", "answer": "ME@example.com"},
        ],
        "created_at": timezone.localtime(by_address.created_at).isoformat(),
    }


def test_the_erasure_deletes_what_the_export_gave(customer, answers):
    _signed_in, _by_address, *others = answers

    counts = anonymise_and_delete_user(customer)

    assert counts["form_answers"] == 2
    assert set(FormAnswer.objects.values_list("pk", flat=True)) == {
        answer.pk for answer in others
    }
