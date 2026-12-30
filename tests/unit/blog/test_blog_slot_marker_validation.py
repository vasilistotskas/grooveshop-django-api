"""Validation of the inside-the-article section marker on blog post bodies.

Matches ``splitBlogArticle`` in the storefront: only one marker, at the
top level, with visible content both before and after it.
"""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction

from blog.factories.post import BlogPostFactory
from blog.validators import validate_blog_slot_marker
from core.utils.sanitize import BLOG_POST_MIDDLE_SLOT, BUILDER_SLOT_ATTR

pytestmark = pytest.mark.assert_english

_MARKER = f'<div {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"></div>'
_EDGE_MESSAGE = (
    "The place of the inside-the-article section needs text above and "
    "below it. Move it between two paragraphs with text."
)


@pytest.mark.parametrize(
    "html",
    [
        None,
        "",
        "<p>Plain article without a marker.</p>",
        f"<p>Before</p>{_MARKER}<p>After</p>",
        f'<p>Before</p>{_MARKER}<p><img src="https://x.test/a.png"></p>',
        f'<p><img src="https://x.test/a.png"></p>{_MARKER}<p>After</p>',
        f'<p {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}">Ignored</p>',
    ],
)
def test_valid_bodies_pass(html):
    validate_blog_slot_marker(html)


@pytest.mark.parametrize(
    "html",
    [
        f"<ul><li><p>a</p>{_MARKER}<p>b</p></li></ul>",
        f"<blockquote><p>a</p>{_MARKER}<p>b</p></blockquote>",
        f"<table><tbody><tr><td>{_MARKER}</td></tr></tbody></table>",
    ],
)
def test_nested_marker_is_refused(html):
    with pytest.raises(ValidationError) as exc:
        validate_blog_slot_marker(html)

    assert [error.code for error in exc.value.error_list] == [
        "slot_marker_nested"
    ]


def test_repeated_markers_are_refused():
    html = f"<p>One</p>{_MARKER}<p>Two</p>{_MARKER}<p>Three</p>"

    with pytest.raises(ValidationError) as exc:
        validate_blog_slot_marker(html)

    assert [error.code for error in exc.value.error_list] == [
        "slot_marker_repeated"
    ]


@pytest.mark.parametrize(
    "html",
    [
        f"{_MARKER}<p>After</p>",
        f"<p>Before</p>{_MARKER}",
        f"<p>&nbsp;</p>{_MARKER}<p>After</p>",
        f"<p>Before</p>{_MARKER}<p>&nbsp;</p>",
    ],
)
def test_edge_marker_is_refused(html):
    with pytest.raises(ValidationError) as exc:
        validate_blog_slot_marker(html)

    assert [error.code for error in exc.value.error_list] == [
        "slot_marker_edge"
    ]


def test_multiple_broken_rules_are_reported_in_order():
    html = f"<blockquote>{_MARKER}</blockquote><p>Text</p>{_MARKER}"

    with pytest.raises(ValidationError) as exc:
        validate_blog_slot_marker(html)

    assert [error.code for error in exc.value.error_list] == [
        "slot_marker_nested",
        "slot_marker_repeated",
        "slot_marker_edge",
    ]


@pytest.mark.django_db
def test_blog_post_save_refuses_last_place_marker_without_full_clean():
    post = BlogPostFactory(slug="blog-slot-edge-refused", body="<p>ok</p>")
    translation = post.translations.first()
    assert translation is not None
    translation.body = f"<p>Only paragraph</p>{_MARKER}"

    with pytest.raises(ValidationError) as exc, transaction.atomic():
        translation.save()

    assert exc.value.message_dict == {"body": [_EDGE_MESSAGE]}
    translation.refresh_from_db()
    assert translation.body == "<p>ok</p>"
