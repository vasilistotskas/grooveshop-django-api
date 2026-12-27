"""Which pages of the blog show a post, and the purge of exactly those.

A store's blog is hundreds of rendered pages, and each one dropped is rendered
again for the next visitor or crawler. A save of a post used to drop them all;
now it drops the lists of posts and the pages that show this post:

* its own page;
* the pages of the posts it can be related to
  (``settings.RELATED_POSTS_STRATEGIES``): those of its category and those that
  share a tag;
* the pages of its series, which name their neighbours.

A save this module cannot answer for purges the whole blog, as a delete and
every write without a signal do (``core.cache.invalidation``): one that moves
the post to another category or series, whose old neighbours it does not know.

Left to a page's own ten minutes: the number of posts a menu gives a category,
as on every page outside the blog, and the ORDER of the related posts in another
category, whose words a new title makes a little more or less rare.
"""

from __future__ import annotations

from django import db
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import m2m_changed, pre_save
from django_tenants import utils as tenant_utils

from blog.models.post import BlogPost
from core.cache.invalidation import mark_model_stale, register_exact_save
from core.cache.queue import PurgeQueue

QUEUE = PurgeQueue("blog:pages", surface="blog_posts")

#: The surface of the whole blog.
_BLOG = "blog"
_UID = "blog:page-purge"


def pages_showing(post_id: int) -> list[str]:
    """The address of each post's page that shows post ``post_id``, without
    its slug (``core.cache.surfaces.nuxt_routes``)."""
    post = (
        BlogPost.objects.filter(pk=post_id)
        .values("category_id", "series_id")
        .first()
    )
    ids = {post_id}
    if post is not None:
        near = Q(tags__blog_posts=post_id)
        for field, value in post.items():
            if value is not None:
                near |= Q(**{field: value})
        ids.update(
            BlogPost.objects.published()
            .filter(near)
            .values_list("pk", flat=True)
        )
    return [f"/blog/post/{pk}" for pk in sorted(ids)]


def _queue_pages_showing(post_id: int) -> bool:
    """Queue them once the transaction has committed: its tags are saved after
    the post itself. A failure there is logged, never the save's."""
    schema_name = db.connection.schema_name

    def queue() -> None:
        with tenant_utils.schema_context(schema_name):
            QUEUE.add(pages_showing(post_id))

    transaction.on_commit(queue, robust=True)
    return True


def _remember_place(sender, instance, **kwargs) -> None:
    """Keep where the post stood before this save, ``None`` for a new one."""
    instance._stored_place = (
        BlogPost._base_manager.filter(pk=instance.pk)
        .values_list("category_id", "series_id")
        .first()
    )


def _saved_post(post: BlogPost) -> bool:
    stored = getattr(post, "_stored_place", None)
    if stored not in (None, (post.category_id, post.series_id)):
        return False
    return _queue_pages_showing(post.pk)


def _lost_tags(sender, action: str, **kwargs) -> None:
    """The posts it shared the tag with are no longer to be found by it."""
    if action in ("post_remove", "post_clear"):
        mark_model_stale(BlogPost)


for _label, _queue_pages in (
    ("blog.BlogPost", _saved_post),
    (
        "blog.BlogPostTranslation",
        lambda row: _queue_pages_showing(row.master_id),
    ),
    ("blog.BlogQuizQuestion", lambda row: _queue_pages_showing(row.post_id)),
    (
        "blog.BlogQuizQuestionTranslation",
        lambda row: _queue_pages_showing(row.master.post_id),
    ),
    ("blog.BlogComment", lambda row: _queue_pages_showing(row.post_id)),
    (
        "blog.BlogCommentTranslation",
        lambda row: _queue_pages_showing(row.master.post_id),
    ),
):
    register_exact_save(_BLOG, _label, _queue_pages)


def connect(*, force: bool = False) -> None:
    """Wire the receivers. Skipped when caching is disabled (nothing is
    cached, so nothing needs purging); ``force`` is for the tests."""
    if getattr(settings, "DISABLE_CACHE", False) and not force:
        return
    pre_save.connect(
        _remember_place, sender=BlogPost, dispatch_uid=_UID, weak=False
    )
    m2m_changed.connect(
        _lost_tags,
        sender=BlogPost.tags.through,
        dispatch_uid=_UID,
        weak=False,
    )


def disconnect() -> None:
    """Undo :func:`connect`, for the tests that wire it with ``force``."""
    pre_save.disconnect(sender=BlogPost, dispatch_uid=_UID)
    m2m_changed.disconnect(sender=BlogPost.tags.through, dispatch_uid=_UID)
