"""The public comment, post, author and review lists filter and search on
their own content. A query parameter naming a field of a person's account
changes nothing.
"""

from __future__ import annotations

import pytest
from django.conf import settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from blog.factories.author import BlogAuthorFactory
from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from product.enum.review import ReviewStatus
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

LANGUAGE = settings.PARLER_DEFAULT_LANGUAGE_CODE


def _person(name: str):
    return UserAccountFactory(
        num_addresses=0,
        email=f"{name}.mailbox@example.com",
        username=f"{name}handle",
        first_name=f"{name}first",
        last_name=f"{name}last",
    )


@pytest.fixture
def people():
    return _person("alpha"), _person("bravo")


@pytest.fixture
def world(people):
    """One author, post, comment and review per person, on one product."""
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    rows: dict[str, list[int]] = {
        "author": [],
        "post": [],
        "comment": [],
        "review": [],
    }
    post = None
    for person in people:
        author = BlogAuthorFactory(user=person)
        own_post = BlogPostFactory(
            author=author,
            num_tags=0,
            num_comments=0,
            is_published=True,
            published_at=None,
        )
        post = post or own_post
        comment = BlogComment(user=person, post=post, approved=True)
        comment.set_current_language(LANGUAGE)
        comment.content = "Nice"
        comment.save()
        comment.likes.add(person)
        review = ProductReviewFactory(
            product=product, user=person, status=ReviewStatus.TRUE
        )
        rows["author"].append(author.pk)
        rows["post"].append(own_post.pk)
        rows["comment"].append(comment.pk)
        rows["review"].append(review.pk)
    assert post is not None
    urls = {
        "comment": [
            reverse("blog-comment-list"),
            reverse("blog-post-comments", args=[post.pk]),
        ],
        "post": [reverse("blog-post-list")],
        "author": [reverse("blog-author-list")],
        "review": [
            reverse("product-review-list"),
            reverse("product-reviews", args=[product.pk]),
        ],
    }
    return rows, urls


def _ids(url: str, params: dict) -> list[int]:
    response = APIClient().get(url, params)
    assert response.status_code == status.HTTP_200_OK, response.data
    return [row["id"] for row in response.data["results"]]


#: Each parameter carries the first person's value, so a filter that read the
#: account would leave the second person's row out.
IGNORED = {
    "comment": [
        {"user__email": "alpha.mailbox"},
        {"user__is_staff": "true"},
        {"user__is_active": "false"},
    ],
    "post": [
        {"author_email": "alpha.mailbox"},
        {"authorEmail": "alpha.mailbox"},
        {"author_name": "alphafirst"},
        {"authorName": "alphahandle"},
    ],
    "author": [
        {"user_email": "alpha.mailbox"},
        {"userEmail": "alpha.mailbox"},
        {"user__email": "alpha.mailbox@example.com"},
        {"user__email__icontains": "alpha.mailbox"},
        {"first_name": "alphafirst"},
        {"last_name": "alphalast"},
        {"full_name": "alphafirst"},
        {"user__first_name": "alphafirst"},
        {"user__first_name__icontains": "alphafirst"},
        {"user__last_name__icontains": "alphalast"},
    ],
    "review": [
        {"user_email": "alpha.mailbox"},
        {"userEmail": "alpha.mailbox"},
        {"user_first_name": "alphafirst"},
        {"user_last_name": "alphalast"},
    ],
}


@pytest.mark.parametrize(
    ("kind", "params"),
    [(kind, params) for kind, cases in IGNORED.items() for params in cases],
    ids=lambda value: value if isinstance(value, str) else next(iter(value)),
)
def test_a_parameter_naming_an_account_field_changes_nothing(
    world, kind, params
):
    rows, urls = world
    for url in urls[kind]:
        assert set(rows[kind]) <= set(_ids(url, params)), url


@pytest.mark.parametrize(
    "term", ["alpha.mailbox@example.com", "alphafirst", "alphalast"]
)
@pytest.mark.parametrize("kind", ["comment", "author", "review"])
def test_a_search_reads_the_content_only(world, kind, term):
    _rows, urls = world
    for url in urls[kind][:1]:
        assert _ids(url, {"search": term}) == [], url


def test_the_comment_list_is_not_narrowed_by_an_account_likes(world, people):
    rows, urls = world
    first, _second = people

    for url in urls["comment"]:
        assert set(rows["comment"]) <= set(_ids(url, {"liked_by": first.pk}))
        assert set(rows["comment"]) <= set(_ids(url, {"likedBy": first.pk}))


def test_an_account_field_is_not_an_author_ordering(world, people):
    _rows, urls = world
    [url] = urls["author"]
    first, second = people
    # The default order is newest first; by that field, the other way round.
    assert first.email < second.email

    assert _ids(url, {"ordering": "user__email"}) == _ids(url, {})
