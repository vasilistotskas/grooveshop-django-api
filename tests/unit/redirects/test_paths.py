"""The address rules both repositories run over
``tests/fixtures/redirects/redirect-cases.json``."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from redirects.paths import (
    encode_target,
    landings,
    lookup,
    normalise,
    with_query,
)

CASES = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "redirects"
        / "redirect-cases.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize(
    "case", CASES["normalise"], ids=lambda case: case["raw"]
)
def test_an_address_is_normalised(case):
    assert normalise(case["raw"]) == case["path"]


@pytest.mark.parametrize(
    "case", CASES["lookup"]["cases"], ids=lambda case: case["request"]
)
def test_a_request_is_answered(case):
    path = normalise(case["request"])
    target = lookup(CASES["lookup"]["redirects"], path) if path else None
    location = (
        None
        if target is None
        else with_query(target, urlsplit(case["request"]).query)
    )

    assert location == case["location"]


def test_the_cases_hold_answers_and_refusals():
    answers = [case["location"] for case in CASES["lookup"]["cases"]]

    assert None in answers
    assert any(answer and re.match("/en/", answer) for answer in answers)


def test_a_redirect_lands_in_both_languages():
    assert landings("/a", "/B/?q=1") == ["/b", "/en/b"]


def test_a_redirect_of_one_language_lands_once():
    assert landings("/en/a", "/b") == ["/b"]


def test_a_target_is_sent_as_ascii_and_keeps_its_escapes():
    assert (
        encode_target("/προϊόν/a%2Fb?q=α&x=1#τ")
        == "/%CF%80%CF%81%CE%BF%CF%8A%CF%8C%CE%BD/a%2Fb?q=%CE%B1&x=1#%CF%84"
    )
