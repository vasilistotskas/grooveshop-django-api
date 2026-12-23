"""Every email speaks the recipient's language.

A template holds no words of its own outside translation tags, so what it
says follows the recipient's language; and no recorded English email carries
Greek text, which would mean a translated name read in another language.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest
from django.conf import settings

TEMPLATES = Path(settings.SRC_DIR) / "core" / "templates" / "emails"
GOLDEN = Path(__file__).parents[2] / "integration" / "emails" / "golden"

#: Words a template says as they are in every language: a carrier's name and
#: two codes.
UNTRANSLATED_NAMES = ("ACS Courier", "SKU", "EUR")

#: What is not text: translation blocks, comments, style, tags, variables.
NOT_TEXT = (
    r"\{%\s*(blocktrans|blocktranslate)\b.*?\{%\s*end\1\s*%\}",
    r"\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}",
    r"\{#.*?#\}",
    r"<style.*?</style>",
    r"<!--.*?-->",
    r"\{%.*?%\}",
    r"\{\{.*?\}\}",
    r"<[^>]*>",
    r"&[a-z]+;|&#\d+;",
)

#: Greek an English email carries on purpose: the Greek tax number's name, and
#: the tax office a sample applicant typed.
ENGLISH_GREEK = ("VAT number (ΑΦΜ)", "Α' Αθηνών")

GREEK = re.compile(r"[Α-ωΆ-ώἀ-ῼ]")


def literal_text(source: str) -> list[str]:
    for pattern in NOT_TEXT:
        source = re.sub(pattern, " ", source, flags=re.DOTALL)
    for name in UNTRANSLATED_NAMES:
        source = source.replace(name, " ")
    return [
        line.strip()
        for line in source.splitlines()
        if re.search(r"[^\W\d_]{2,}", line)
    ]


@pytest.mark.parametrize(
    "template",
    sorted(TEMPLATES.rglob("*.html")) + sorted(TEMPLATES.rglob("*.txt")),
    ids=lambda path: str(path.relative_to(TEMPLATES)),
)
def test_a_template_has_no_words_outside_translation_tags(template):
    assert literal_text(template.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "recorded",
    sorted(GOLDEN.glob("*/en.*")),
    ids=lambda path: f"{path.parent.name}/{path.name}",
)
def test_a_recorded_english_email_has_no_greek(recorded):
    text = html.unescape(recorded.read_text(encoding="utf-8"))
    for allowed in ENGLISH_GREEK:
        text = text.replace(allowed, "")

    assert [line for line in text.splitlines() if GREEK.search(line)] == []
