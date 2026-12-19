"""``GET /blog/post?search=`` matches what a reader sees, not the stored HTML.

A post's body is rich-text HTML, so an ``icontains`` over it matched markup
words (``div``, ``href``, an image's file name) and found posts that show none
of them. The list searches the title, the subtitle and the category and tag
names. Shoppers' blog search is Meilisearch (``/api/v1/search/blog/post``),
which indexes a plain-text projection of the body; this endpoint serves API
callers, so it does not repeat that.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory

pytestmark = pytest.mark.django_db


def _category(name: str = "Misc"):
    # The factory gives a post a random existing category, so a test that
    # searches by category name names the category itself.
    category = BlogCategoryFactory()
    # Every language: the search matches any translation, so a factory
    # name left in another language could match a term by chance.
    for language in category.get_available_languages():
        category.set_current_language(language)
        category.name = name
        category.save()
    return category


def _post(
    *,
    title: str,
    subtitle: str = "Sub",
    body: str = "<p>Text</p>",
    category=None,
):
    post = BlogPostFactory(is_published=True, category=category or _category())
    # Every language, as for the category: the factory's English title
    # ("How to Build Strong Relationships") would match "strong".
    for language in post.get_available_languages():
        post.set_current_language(language)
        post.title = title
        post.subtitle = subtitle
        post.body = body
        post.save()
    return post


def _found(term: str) -> list[int]:
    response = APIClient().get(reverse("blog-post-list"), {"search": term})
    assert response.status_code == 200
    return [row["id"] for row in response.json()["results"]]


def test_a_word_that_is_only_markup_or_hidden_in_the_body_finds_nothing():
    _post(
        title="Alpha",
        body=(
            '<div class="intro"><a href="https://example.com/zebranote.jpg">'
            "<strong>Bold</strong></a></div>"
        ),
    )

    assert _found("div") == []
    assert _found("href") == []
    assert _found("strong") == []
    assert _found("zebranote") == []


def test_a_word_of_the_title_still_finds_the_post():
    post = _post(title="Σχετικά με εμάς", body="<p>Κείμενο</p>")
    _post(title="Another")

    assert _found("Σχετικά") == [post.pk]


def test_a_word_of_the_subtitle_still_finds_the_post():
    post = _post(title="Alpha", subtitle="Ένας ξεχωριστός υπότιτλος")
    _post(title="Another")

    assert _found("υπότιτλος") == [post.pk]


def test_a_category_name_still_finds_the_post():
    post = _post(title="Alpha", category=_category("Ταξίδια"))
    _post(title="Another")

    assert _found("Ταξίδια") == [post.pk]
