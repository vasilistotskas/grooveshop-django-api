"""A save of a post drops the lists of posts and the pages that show the post,
not every page of the blog; a write whose reach is not known drops them all."""

from __future__ import annotations

from unittest import mock

import pytest
from django.db import DatabaseError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from blog import page_purge
from blog.factories.author import BlogAuthorFactory
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.factories.tag import BlogTagFactory
from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from blog.models.quiz import BlogQuizQuestion
from blog.models.series import BlogSeries
from blog.views.post import BlogPostViewSet
from core.cache import invalidation
from core.cache.nuxt import NuxtPurgeResult
from core.cache.registry import get_surface
from core.cache.surfaces import nuxt_routes
from core.utils.i18n import store_language
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import submit_change_page
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

WHOLE_BLOG = nuxt_routes("/blog")[0]


@pytest.fixture
def storefront(settings):
    """The purges sent to the storefront, through the real queue."""
    settings.DISABLE_CACHE = False
    pending = invalidation._pending_codes(connection.schema_name)
    invalidation.connect_surface_invalidation(force=True)
    page_purge.connect(force=True)
    with (
        mock.patch("core.tasks.invalidate_cache_surfaces_task.apply_async"),
        mock.patch("core.cache.service.nuxt_client") as nuxt,
        mock.patch("core.cache.service.gateway_client") as gateway,
        mock.patch("core.cache.service.edge_cache"),
        mock.patch("core.cache.service.cache_instance") as django_cache,
    ):
        nuxt.request_purge.return_value = NuxtPurgeResult(
            matched=0, deleted=0, blocked=0
        )
        gateway.invalidate_feeds.return_value = mock.Mock(removed=0, error=None)
        django_cache.keys.return_value = []
        yield nuxt.request_purge
        _sent(nuxt.request_purge)
    page_purge.disconnect()
    invalidation.disconnect_surface_invalidation()
    pending.clear()


def _sent(storefront) -> set[str]:
    """The page patterns the writes so far purge."""
    storefront.reset_mock()
    invalidation.run_queued_purge()
    return {
        pattern
        for call in storefront.call_args_list
        for pattern in call.args[0]
        if ":routes:" in pattern and "sitemap" not in pattern
    }


def _posts(purged: set[str]) -> set[int]:
    """The posts whose pages are among ``purged``."""
    assert WHOLE_BLOG not in purged, "the whole blog was purged"
    assert nuxt_routes("/blog/category")[0] in purged, "the lists were not"
    marker = "blogpost"
    return {
        int(pattern.split(marker)[1].strip("*"))
        for pattern in purged
        if marker in pattern
    }


@pytest.fixture
def blog(storefront):
    """Six live posts: ``mate`` shares the category of ``post``, ``tagged`` a
    tag, ``part`` the series, ``apart`` and ``draft`` (of its category, not
    published) nothing that shows."""
    author, here, there = (
        BlogAuthorFactory(),
        BlogCategoryFactory(),
        BlogCategoryFactory(),
    )
    series = BlogSeries.objects.create()

    def make(category, **fields):
        return BlogPostFactory(
            author=author,
            category=category,
            **{
                "is_published": True,
                "num_tags": 0,
                "num_comments": 0,
                **fields,
            },
        )

    tag = BlogTagFactory(active=True)
    posts = {
        "post": make(here, series=series),
        "mate": make(here),
        "tagged": make(there),
        "part": make(there, series=series),
        "apart": make(there),
        "draft": make(here, is_published=False),
    }
    posts["post"].tags.add(tag)
    posts["tagged"].tags.add(tag)
    _sent(storefront)
    return posts


def _title(post):
    row = post.translations.first()
    row.title = "Another title"
    row.save()


def _question(post):
    BlogQuizQuestion.objects.create(post=post, correct_option=1)


def _comment(post):
    comment = BlogComment.objects.create(
        post=post, user=post.author.user, approved=False
    )
    comment.approved = True
    comment.save()


@pytest.mark.parametrize(
    "write",
    [lambda post: post.save(), _title, _question, _comment],
    ids=["post", "translation", "question", "comment"],
)
def test_a_save_purges_the_lists_and_the_pages_that_show_the_post(
    blog, storefront, write
):
    write(BlogPost.objects.get(pk=blog["post"].pk))

    assert _posts(_sent(storefront)) == {
        blog[name].pk for name in ("post", "mate", "tagged", "part")
    }


def test_every_named_save_is_one_the_blog_is_purged_for():
    """A label that names no model would leave its saves to the whole blog."""
    named = {
        label for code, label in invalidation._exact_saves if code == "blog"
    }

    assert len(named) == 6
    assert named <= set(get_surface("blog").invalidated_by)


def test_a_new_post_reaches_the_posts_it_joins(blog, storefront):
    new = BlogPostFactory(
        author=blog["post"].author,
        category=blog["mate"].category,
        is_published=True,
        num_tags=0,
        num_comments=0,
    )

    assert _posts(_sent(storefront)) >= {
        new.pk,
        blog["post"].pk,
        blog["mate"].pk,
    }


def test_the_admins_form_purges_no_more_than_the_post(blog, storefront):
    """A draft published from its page, with a quiz: all the form saves."""
    client = Client()
    client.force_login(
        UserAccountFactory(is_staff=True, is_superuser=True, num_addresses=0),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    _sent(storefront)
    draft = blog["draft"]

    response = submit_change_page(
        client,
        reverse("admin:blog_blogpost_change", args=[draft.pk]),
        **{
            "is_published": "on",
            "title": "A post that goes live",
            "tags": [str(tag.pk) for tag in blog["post"].tags.all()],
            "quiz_questions-TOTAL_FORMS": "1",
            "quiz_questions-0-question": "Which one?",
            "quiz_questions-0-option_1": "This",
            "quiz_questions-0-option_2": "That",
            "quiz_questions-0-correct_option": "2",
        },
    )

    assert response.status_code == 302, response.context_data["errors"]
    draft.refresh_from_db()
    assert draft.is_published
    assert _posts(_sent(storefront)) == {
        blog[name].pk for name in ("draft", "post", "mate", "tagged")
    }


def test_the_tags_saved_after_the_post_count(blog, storefront):
    tag = BlogTagFactory(active=True)
    blog["apart"].tags.add(tag)
    _sent(storefront)

    with mock.patch.object(transaction, "on_commit") as on_commit:
        blog["mate"].save()
        blog["mate"].tags.add(tag)
    for call in on_commit.call_args_list:
        call.args[0]()

    assert blog["apart"].pk in _posts(_sent(storefront))


def test_unpublishing_drops_the_pages_that_link_to_it(blog, storefront):
    post = BlogPost.objects.get(pk=blog["post"].pk)
    post.is_published = False
    post.save()

    assert _posts(_sent(storefront)) == {
        blog[name].pk for name in ("post", "mate", "tagged", "part")
    }


def _move(post, blog):
    post.category = blog["apart"].category
    post.save()


def _leave_series(post, blog):
    post.series = None
    post.series_position = None
    post.save()


def _move_comment(post, blog):
    comment = BlogComment.objects.create(post=post, user=post.author.user)
    invalidation.run_queued_purge()
    comment.post = blog["apart"]
    comment.save()


@pytest.mark.parametrize(
    "write",
    [
        _move,
        _move_comment,
        _leave_series,
        lambda post, blog: post.delete(),
        lambda post, blog: post.tags.clear(),
        lambda post, blog: post.tags.remove(*post.tags.all()),
        lambda post, blog: invalidation.mark_model_stale(BlogPost),
        lambda post, blog: post.category.save(),
    ],
    ids=[
        "moved",
        "comment moved to another post",
        "left its series",
        "deleted",
        "tags cleared",
        "tag removed",
        "bulk write",
        "category",
    ],
)
def test_a_write_whose_reach_is_unknown_purges_the_whole_blog(
    blog, storefront, write
):
    write(BlogPost.objects.get(pk=blog["post"].pk), blog)

    assert WHOLE_BLOG in _sent(storefront)


def test_a_batch_the_storefront_refused_is_purged_again(blog, storefront):
    blog["apart"].save()
    storefront.return_value.error = "nuxt down"
    _sent(storefront)

    storefront.return_value.error = None
    blog["mate"].save()

    assert blog["apart"].pk in _posts(_sent(storefront))


def test_pages_that_cannot_be_worked_out_purge_the_whole_blog(blog, storefront):
    """And the save itself stands."""
    post = blog["post"]
    post.featured = True
    with mock.patch.object(
        page_purge, "pages_showing", side_effect=DatabaseError
    ):
        post.save()

    assert WHOLE_BLOG in _sent(storefront)
    assert BlogPost.objects.get(pk=post.pk).featured


def test_a_comment_without_a_post_is_no_page(blog, storefront):
    BlogComment.objects.create(user=blog["post"].author.user)

    assert not any("None" in pattern for pattern in _sent(storefront))


def test_the_posts_of_a_transaction_are_worked_out_once(blog, storefront):
    """However many rows of theirs it saves."""
    with (
        mock.patch.object(transaction, "on_commit") as on_commit,
        mock.patch.object(
            page_purge, "pages_showing", wraps=page_purge.pages_showing
        ) as pages_showing,
    ):
        for name in ("post", "apart"):
            blog[name].save()
            _title(blog[name])
            _question(blog[name])
        for call in on_commit.call_args_list:
            call.args[0]()

    pages_showing.assert_called_once_with(
        sorted([blog["post"].pk, blog["apart"].pk])
    )


def test_the_neighbours_are_read_once_each(blog):
    """In one query without a join on the tags, which gave each post again for
    every tag and every post that has it."""
    tags = [BlogTagFactory(active=True) for _ in range(3)]
    for post in blog.values():
        post.tags.add(*tags)

    with CaptureQueriesContext(connection) as queries:
        pages = page_purge.pages_showing([blog["post"].pk])

    assert len(queries) == 1
    with connection.cursor() as cursor:
        cursor.execute(queries[0]["sql"])
        rows = [pk for (pk,) in cursor.fetchall()]
    live = sorted(blog[name].pk for name in blog if name != "draft")
    assert sorted(rows) == live
    assert pages == [f"/blog/post/{pk}" for pk in live]


def test_no_page_that_relates_to_a_post_is_missed(blog):
    """The rule here against the strategies themselves, for every post."""
    strategy = BlogPostViewSet().related_posts_strategy
    language = store_language()
    for post in blog.values():
        post.set_current_language(language)
        post.title = f"Ίδιο θέμα {post.pk}"
        post.save()
    published = [p for name, p in blog.items() if name != "draft"]
    seen = 0
    for reader in published:
        for shown in strategy.get_related_posts(reader):
            seen += 1
            assert f"/blog/post/{reader.pk}" in page_purge.pages_showing(
                [shown.pk]
            )
    assert seen
