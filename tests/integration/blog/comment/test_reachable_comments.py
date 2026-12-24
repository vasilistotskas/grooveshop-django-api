"""A reply under a comment that waits is neither counted nor listed."""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from blog.factories.comment import BlogCommentFactory
from blog.factories.post import BlogPostFactory
from blog.filters.post import BlogPostFilter
from blog.models.post import BlogPost

pytestmark = pytest.mark.django_db


@pytest.fixture
def thread():
    """An approved comment, a waiting one, and an approved reply two levels
    under the waiting one."""
    post = BlogPostFactory(is_published=True)
    top = BlogCommentFactory(post=post, approved=True, parent=None)
    waiting = BlogCommentFactory(post=post, approved=False, parent=None)
    reply = BlogCommentFactory(post=post, approved=True, parent=waiting)
    BlogCommentFactory(post=post, approved=True, parent=reply)
    return post, top


def test_the_post_counts_only_what_a_reader_can_open(thread):
    post, _top = thread

    annotated = BlogPost.objects.with_comments_count().get(pk=post.pk)

    assert annotated.comments_count == 1
    assert BlogPost.objects.get(pk=post.pk).comments_count == 1


def test_min_comments_counts_the_same_way(thread):
    post, _top = thread
    posts = BlogPost.objects.filter(pk=post.pk)

    assert [p.pk for p in BlogPostFilter({"min_comments": 1}, posts).qs] == [
        post.pk
    ]
    assert list(BlogPostFilter({"min_comments": 2}, posts).qs) == []


@pytest.mark.parametrize(
    ("url_name", "kwargs", "query"),
    [
        ("blog-post-comments", "post", {}),
        ("blog-comment-list", None, {"post": "post"}),
    ],
)
def test_flat_lists_leave_the_hidden_replies_out(
    thread, url_name, kwargs, query
):
    post, top = thread
    url = reverse(url_name, kwargs={"pk": post.pk} if kwargs else None)
    params = {key: post.pk for key in query}

    response = APIClient().get(url, params)

    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [top.pk]


def test_a_thread_and_its_count_leave_the_hidden_replies_out():
    post = BlogPostFactory(is_published=True)
    top = BlogCommentFactory(post=post, approved=True, parent=None)
    shown = BlogCommentFactory(post=post, approved=True, parent=top)
    waiting = BlogCommentFactory(post=post, approved=False, parent=top)
    BlogCommentFactory(post=post, approved=True, parent=waiting)
    top.refresh_from_db()

    response = APIClient().get(
        reverse("blog-comment-thread", kwargs={"pk": top.pk})
    )

    assert response.status_code == 200
    assert sorted(row["id"] for row in response.json()["results"]) == sorted(
        [top.pk, shown.pk]
    )
    assert top.approved_descendants_count == 1
