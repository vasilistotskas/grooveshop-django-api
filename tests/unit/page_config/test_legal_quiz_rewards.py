"""The generated section on the points for a blog post's quiz."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import DEFAULT_DB_ALIAS, connections

from page_config.legal_disclosures import expand_generated_blocks
from tests.utils.staff import store_tenant
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)

pytestmark = pytest.mark.django_db

MARKER = '<div id="quiz-rewards"><p>note</p></div>'


@pytest.fixture
def paying_store():
    switch_store_settings(LOYALTY_ENABLED=True)
    set_store_setting_int("LOYALTY_QUIZ_POINTS", 10)
    set_store_setting_int("LOYALTY_QUIZ_DAILY_LIMIT", 1)


@pytest.mark.parametrize(
    ("language", "start"),
    [
        (
            "en",
            '<section id="quiz-rewards"><h2>Points for Blog quizzes</h2>',
        ),
        ("el", '<section id="quiz-rewards"><h2>Πόντοι για τα κουίζ του Blog'),
    ],
)
def test_a_store_that_pays_shows_the_section(paying_store, language, start):
    served = expand_generated_blocks(MARKER, language=language)

    assert served.startswith(start)
    assert served.rstrip().endswith("</section>")


@pytest.mark.parametrize(
    "stop",
    [
        lambda: set_store_setting_int("LOYALTY_QUIZ_POINTS", 0),
        lambda: set_store_setting_int("LOYALTY_QUIZ_DAILY_LIMIT", 0),
        lambda: switch_store_settings(LOYALTY_ENABLED=False),
    ],
)
def test_a_store_that_pays_nothing_shows_none(paying_store, stop):
    stop()

    assert expand_generated_blocks(MARKER, language="en") == ""


def test_a_store_without_the_blog_shows_none(paying_store):
    tenant = store_tenant("quiz_no_blog", blog_enabled=False)

    with patch.object(connections[DEFAULT_DB_ALIAS], "tenant", tenant):
        assert expand_generated_blocks(MARKER, language="en") == ""
