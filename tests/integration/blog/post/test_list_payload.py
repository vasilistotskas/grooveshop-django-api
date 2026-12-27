"""A list of posts carries what a card shows, never the article.

The post cards read the title and subtitle, the counts and the image; the
body (a whole article), the SEO copy and the list of users who liked the
post belong to the post page. They used to ride in every list, and in
every list a post is embedded in, which put 100 to 200 KB of other posts'
articles into the page payload of a post, a category and an author.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from blog.factories.author import BlogAuthorFactory
from blog.factories.post import BlogPostFactory
from blog.models.post import BlogPostTranslation
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

CARD_TRANSLATION_FIELDS = {"title", "subtitle"}
ARTICLE_TRANSLATION_FIELDS = {
    "body",
    "seoTitle",
    "seoDescription",
    "seoKeywords",
}


@pytest.fixture
def post():
    author = BlogAuthorFactory(user=UserAccountFactory())
    post = BlogPostFactory(author=author, featured=True)
    post.likes.add(UserAccountFactory(), UserAccountFactory())
    return post


@pytest.fixture
def client():
    return APIClient()


def _assert_card(item):
    assert "likes" not in item
    assert item["likesCount"] == 2
    assert item["contentPreview"]
    assert item["translatedLocales"] == ["el", "en"]
    assert item["translations"], "no translations at all"
    for fields in item["translations"].values():
        assert set(fields) == CARD_TRANSLATION_FIELDS
        assert fields["title"]
        assert not ARTICLE_TRANSLATION_FIELDS & set(fields)


@pytest.mark.parametrize("route", ["list", "trending", "popular", "featured"])
def test_post_lists_are_cards(client, post, route):
    name = "blog-post-list" if route == "list" else f"blog-post-{route}"

    response = client.get(reverse(name))

    assert response.status_code == status.HTTP_200_OK
    results = response.json()["results"]
    _assert_card(next(item for item in results if item["id"] == post.id))


def test_related_posts_are_cards(client, post):
    other = BlogPostFactory(category=post.category, author=post.author)
    other.likes.add(UserAccountFactory(), UserAccountFactory())

    response = client.get(reverse("blog-post-related_posts", args=[post.id]))

    assert response.status_code == status.HTTP_200_OK
    for item in response.json():
        assert "likes" not in item
        for fields in item["translations"].values():
            assert set(fields) == CARD_TRANSLATION_FIELDS


def test_category_and_author_post_lists_are_cards(client, post):
    for url in (
        reverse("blog-category-posts", args=[post.category_id]),
        reverse("blog-author-posts", args=[post.author_id]),
    ):
        response = client.get(url)

        assert response.status_code == status.HTTP_200_OK
        _assert_card(
            next(
                item
                for item in response.json()["results"]
                if item["id"] == post.id
            )
        )


def test_the_posts_an_author_embeds_are_cards(client, post):
    response = client.get(reverse("blog-author-detail", args=[post.author_id]))

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["recentPosts"] and body["topPosts"]
    for item in (*body["recentPosts"], *body["topPosts"]):
        assert "likes" not in item
        for fields in item["translations"].values():
            assert set(fields) == CARD_TRANSLATION_FIELDS


def test_the_post_page_keeps_the_article(client, post):
    response = client.get(reverse("blog-post-detail", args=[post.id]))

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["likesCount"] == 2
    assert body["userHasLiked"] is False
    assert "likes" not in body
    for fields in body["translations"].values():
        assert ARTICLE_TRANSLATION_FIELDS <= set(fields)
        assert fields["body"]
    # The author it embeds lists its other posts as cards.
    for item in body["author"]["recentPosts"]:
        assert "likes" not in item
        assert "body" not in next(iter(item["translations"].values()))


def _post_in_list(client: APIClient, post_id: int) -> dict:
    response = client.get(reverse("blog-post-list"))
    assert response.status_code == status.HTTP_200_OK
    return next(
        item for item in response.json()["results"] if item["id"] == post_id
    )


def test_translated_locales_excludes_emptied_body(client, post):
    """A translation row with a title and an emptied body is not listed."""
    BlogPostTranslation.objects.filter(master=post, language_code="el").update(
        title="Ελληνικός τίτλος", body="<p>Πραγματικό κείμενο</p>"
    )
    BlogPostTranslation.objects.filter(master=post, language_code="en").update(
        title="English title", body="<p></p>"
    )

    list_item = _post_in_list(client, post.id)
    detail = client.get(reverse("blog-post-detail", args=[post.id])).json()

    assert list_item["translatedLocales"] == ["el"]
    assert detail["translatedLocales"] == ["el"]


def test_translated_locales_includes_image_only_body(client, post):
    """A body holding only an image with a source counts as visible content."""
    BlogPostTranslation.objects.filter(master=post, language_code="el").update(
        title="Μόνο τίτλος", body="<p>&nbsp;</p>"
    )
    BlogPostTranslation.objects.filter(master=post, language_code="en").update(
        title="Picture post",
        body='<p><img src="https://example.com/photo.jpg" alt="Photo"></p>',
    )

    list_item = _post_in_list(client, post.id)
    detail = client.get(reverse("blog-post-detail", args=[post.id])).json()

    assert list_item["translatedLocales"] == ["en"]
    assert detail["translatedLocales"] == ["en"]


def test_translated_locales_is_sorted_and_matches_detail(client, post):
    BlogPostTranslation.objects.filter(master=post, language_code="en").update(
        body="<p>English body</p>"
    )
    BlogPostTranslation.objects.filter(master=post, language_code="el").update(
        body="<p>Ελληνικό κείμενο</p>"
    )

    list_item = _post_in_list(client, post.id)
    detail = client.get(reverse("blog-post-detail", args=[post.id])).json()

    assert list_item["translatedLocales"] == ["el", "en"]
    assert detail["translatedLocales"] == ["el", "en"]


def test_translated_locales_empty_when_no_body_is_visible(client, post):
    BlogPostTranslation.objects.filter(master=post).update(body="<p></p>")

    list_item = _post_in_list(client, post.id)
    detail = client.get(reverse("blog-post-detail", args=[post.id])).json()

    assert list_item["translatedLocales"] == []
    assert detail["translatedLocales"] == []
