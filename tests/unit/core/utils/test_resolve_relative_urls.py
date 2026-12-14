"""Rich text sent away from the site gets its relative links made absolute.

An email has no address to resolve a path against, so a link a store
wrote as ``/blog/12`` would not open from the customer's inbox.
"""

from __future__ import annotations

import pytest

from core.utils.sanitize import resolve_relative_urls, sanitize_html

BASE = "https://shop.example"


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        ("/blog/post/12/article", f"{BASE}/blog/post/12/article"),
        ("blog/post/12", f"{BASE}/blog/post/12"),
        ("/products?page=2", f"{BASE}/products?page=2"),
        ("https://other.example/x", "https://other.example/x"),
        ("mailto:shop@example.com", "mailto:shop@example.com"),
        ("tel:+302100000000", "tel:+302100000000"),
        ("#bank-details", "#bank-details"),
    ],
)
def test_a_link_is_resolved_against_the_store(written, sent):
    html = sanitize_html(f'<p><a href="{written}">x</a></p>')

    assert f'href="{sent}"' in resolve_relative_urls(html, BASE)


def test_an_image_source_is_resolved_too():
    html = sanitize_html('<p><img src="/media/logo.png" alt="logo"></p>')

    assert f'src="{BASE}/media/logo.png"' in resolve_relative_urls(
        html, f"{BASE}/"
    )


def test_text_already_under_the_policy_is_otherwise_unchanged():
    html = sanitize_html(
        '<p class="x">A &amp; B <strong>bold</strong> '
        '<a href="https://other.example/">link</a></p>'
    )

    assert resolve_relative_urls(html, BASE) == html


def test_empty_text_stays_empty():
    assert resolve_relative_urls("", BASE) == ""
