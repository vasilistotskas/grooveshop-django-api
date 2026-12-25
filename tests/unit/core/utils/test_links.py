"""What counts as a link in a text that may hold none."""

from __future__ import annotations

import time

import pytest

from core.utils.links import first_link


@pytest.mark.parametrize(
    ("text", "link"),
    [
        ("See https://example.com/a?b=1 now", "https://example.com/a?b=1"),
        ("ftp://files", "ftp://files"),
        ("Δες www.example.gr", "www.example.gr"),
        ("Write to mailto:us", "mailto:us"),
        ("Call tel:123", "tel:123"),
        ("On example.gr you find it", "example.gr"),
        ("On shop.example.co.uk/page", "shop.example"),
        ("EXAMPLE.GR", "EXAMPLE.GR"),
        ("(example.com)", "example.com"),
        ("στο κατάστημα.ελ θα το βρεις", "κατάστημα.ελ"),
        ("στο κατάστημα.gr θα το βρεις", "κατάστημα.gr"),
        ("Δες το ΜΑΓΑΖΊ.COM.", "ΜΑΓΑΖΊ.COM"),
        ("shop.μαγαζί.eu/νέα", "μαγαζί.eu"),
        # Full-width letters and dot read the same to a shopper.
        ("ｅｘａｍｐｌｅ．ｇｒ", "example.gr"),
        # A space settles it, and the refusal quotes what to look at.
        ("It is great.Thanks", "great.Thanks"),
    ],
)
def test_a_link_is_found(text, link):
    assert first_link(text) == link


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Thank you. We are glad.",
        "Ευχαριστούμε.Το προϊόν είναι νέο.",
        "Χάρηκα πολύ.Ευχαριστώ",
        "It costs 10.50 and weighs 2.5kg",
        "e.g. a case, i.e. a cover, at 5 p.m.",
        "Ναι/όχι, 24/7, κ.λπ.",
        "Wait... what",
        "Version 2.0.1",
        "awww.",
    ],
)
def test_ordinary_text_has_none(text):
    assert first_link(text) is None


def test_a_long_run_without_a_link_is_read_in_linear_time():
    started = time.perf_counter()
    assert first_link("a-" * 50_000) is None
    assert first_link("α" * 100_000) is None
    assert time.perf_counter() - started < 2
