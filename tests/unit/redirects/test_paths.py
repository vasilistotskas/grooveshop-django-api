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


LOOKUPS = [
    (store, case) for store in CASES["lookup"] for case in store["cases"]
]


def served(store) -> list[str]:
    return [f"/{locale}" for locale in store["locales"] if locale != "el"]


@pytest.mark.parametrize(
    ("store", "case"),
    LOOKUPS,
    ids=[f"{store['name']}: {case['request']}" for store, case in LOOKUPS],
)
def test_a_request_is_answered(store, case):
    path = normalise(case["request"])
    target = (
        lookup(store["redirects"], path, served=served(store)) if path else None
    )
    location = (
        None
        if target is None
        else with_query(target, urlsplit(case["request"]).query)
    )

    assert location == case["location"]


def test_the_cases_cover_one_and_two_languages():
    assert {tuple(store["locales"]) for store in CASES["lookup"]} == {
        ("el",),
        ("el", "en"),
    }
    answers = [case["location"] for _store, case in LOOKUPS]
    assert None in answers
    assert any(answer and re.match("/en/", answer) for answer in answers)


def test_a_redirect_lands_in_both_languages():
    redirects = {"/a": "/B/?q=1"}

    assert landings(redirects, "/a", served=["/en"]) == ["/b", "/en/b"]
    assert landings(redirects, "/a", served=[]) == ["/b"]


def test_a_language_with_its_own_redirect_is_not_asked():
    redirects = {"/a": "/b", "/en/a": "/c"}

    assert landings(redirects, "/a", served=["/en"]) == ["/b"]
    assert landings(redirects, "/en/a", served=["/en"]) == ["/c"]


def test_a_target_is_sent_as_ascii_and_keeps_its_escapes():
    assert (
        encode_target("/προϊόν/a%2Fb?q=α&x=1#τ")
        == "/%CF%80%CF%81%CE%BF%CF%8A%CF%8C%CE%BD/a%2Fb?q=%CE%B1&x=1#%CF%84"
    )
