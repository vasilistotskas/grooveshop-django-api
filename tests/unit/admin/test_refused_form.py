"""The line above a form the admin refuses, in the reader's language.

Unfold writes it (``unfold/helpers/messages/errornote.html``) as a plural.
Django's Greek has the two texts apart, so the line stayed English under the
Greek admin (django#1228)."""

from __future__ import annotations

import re

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import translation

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from user.factories.account import UserAccountFactory


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("language", "line"),
    [
        ("el", "Διορθώστε τα παρακάτω σφάλματα."),
        ("en", "Please correct the errors below."),
    ],
)
def test_the_line_above_a_refused_form(language, line):
    client = Client()
    client.force_login(
        UserAccountFactory(is_staff=True, is_superuser=True, num_addresses=0),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    with translation.override(language):
        url = reverse("admin:page_config_contentpage_add")

    response = client.post(url, {})

    assert response.status_code == 200
    notes = re.findall(
        r'<p class="errornote [^>]*>(.*?)</p>',
        response.content.decode(),
        re.DOTALL,
    )
    assert [note.strip() for note in notes] == [line]
