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
every write without a signal do (``core.cache.invalidation``): one that moves a
post to another category or series, or a comment to another post, whose old
neighbours it does not know. So does one whose pages could not be worked out.

Left to a page's own lifetime (ten minutes fresh, then once more to the next
visitor while it is rendered again), on the pages of the other posts:

* the number of posts a menu gives a category, as on every page outside the
  blog;
* the number of comments on the cards of a band of posts in the post template;
* which posts of ITS category a page relates first: a new title makes its words
  a little more or less rare in the whole store. They are live posts of that
  category all the same.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable

from django import db
from django.conf import settings
from django.db import transaction
from django.db.models import Model, Q
from django.db.models.signals import m2m_changed, pre_save
from django_tenants import utils as tenant_utils

from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from core.cache import invalidation
from core.cache.queue import PurgeQueue

logger = logging.getLogger(__name__)

QUEUE = PurgeQueue("blog:pages", surface="blog_posts")

#: The surface of the whole blog.
_BLOG = "blog"
_UID = "blog:page-purge"


#: What says which pages show a row: a save that changes it moves the row.
_PLACE: dict[type[Model], tuple[str, ...]] = {
    BlogPost: ("category_id", "series_id"),
    BlogComment: ("post_id",),
}


def pages_showing(post_ids: Iterable[int]) -> list[str]:
    """The address of each post's page that shows one of the posts
    ``post_ids``, without its slug (``core.cache.surfaces.nuxt_routes``)."""
    ids = set(post_ids)
    changed = BlogPost.objects.filter(pk__in=ids).order_by()
    # Subqueries, not joins: a join on the tags gives each post once for every
    # tag and every post that has it.
    tagged = BlogPost.tags.through.objects
    near = (
        Q(category__in=changed.values("category"))
        | Q(series__in=changed.values("series"))
        | Q(
            pk__in=tagged.filter(
                blogtag__in=tagged.filter(blogpost__in=ids).values("blogtag")
            ).values("blogpost")
        )
    )
    ids.update(
        BlogPost.objects.published()
        .filter(near)
        .order_by()
        .values_list("pk", flat=True)
    )
    return [f"/blog/post/{pk}" for pk in sorted(ids)]


#: The posts this thread's transaction changed, by store.
_changed = threading.local()


def _changed_posts(schema_name: str) -> set[int]:
    by_schema = vars(_changed).setdefault("posts", {})
    return by_schema.setdefault(schema_name, set())


def _flush(schema_name: str) -> None:
    """Queue the pages that show the posts of this transaction, once: every
    save registers this and the first to run drains the set. A transaction
    that rolls back leaves its posts to the next one, which then purges what
    it need not."""
    changed = _changed_posts(schema_name)
    if not changed:
        return
    ids = sorted(changed)
    changed.clear()
    with tenant_utils.schema_context(schema_name):
        try:
            QUEUE.add(pages_showing(ids))
        except Exception:
            logger.exception(
                "The pages that show the posts %s could not be worked out; "
                "the whole blog is purged",
                ids,
            )
            invalidation.mark_surface_stale(_BLOG)


def _queue_pages_showing(post_id: int | None) -> bool:
    """Queue them once the transaction has committed: a post's tags are saved
    after the post itself. A failure there is never the save's."""
    if post_id is None:
        return False
    schema_name = db.connection.schema_name
    _changed_posts(schema_name).add(post_id)
    transaction.on_commit(lambda: _flush(schema_name), robust=True)
    return True


def _remember_place(sender, instance, **kwargs) -> None:
    """Keep where the row stood before this save, ``None`` for a new one."""
    instance._stored_place = (
        sender._base_manager.filter(pk=instance.pk)
        .values_list(*_PLACE[sender])
        .first()
    )


def _moved(row: Model) -> bool:
    place = tuple(getattr(row, field) for field in _PLACE[type(row)])
    return getattr(row, "_stored_place", None) not in (None, place)


def _saved_post(post: BlogPost) -> bool:
    return not _moved(post) and _queue_pages_showing(post.pk)


def _saved_comment(comment: BlogComment) -> bool:
    return not _moved(comment) and _queue_pages_showing(comment.post_id)


def _lost_tags(sender, action: str, **kwargs) -> None:
    """The posts it shared the tag with are no longer to be found by it."""
    if action in ("post_remove", "post_clear"):
        invalidation.mark_model_stale(BlogPost)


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
    ("blog.BlogComment", _saved_comment),
    (
        "blog.BlogCommentTranslation",
        lambda row: _queue_pages_showing(row.master.post_id),
    ),
):
    invalidation.register_exact_save(_BLOG, _label, _queue_pages)


def connect(*, force: bool = False) -> None:
    """Wire the receivers. Skipped when caching is disabled (nothing is
    cached, so nothing needs purging); ``force`` is for the tests."""
    if getattr(settings, "DISABLE_CACHE", False) and not force:
        return
    for model in _PLACE:
        pre_save.connect(
            _remember_place, sender=model, dispatch_uid=_UID, weak=False
        )
    m2m_changed.connect(
        _lost_tags,
        sender=BlogPost.tags.through,
        dispatch_uid=_UID,
        weak=False,
    )


def disconnect() -> None:
    """Undo :func:`connect`, for the tests that wire it with ``force``."""
    for model in _PLACE:
        pre_save.disconnect(sender=model, dispatch_uid=_UID)
    m2m_changed.disconnect(sender=BlogPost.tags.through, dispatch_uid=_UID)
