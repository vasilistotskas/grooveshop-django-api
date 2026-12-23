import logging

from django.conf import settings
from django.db.models.signals import m2m_changed, post_save, pre_delete
from django.dispatch import receiver

from blog.models import BlogAuthor, BlogCategory, BlogComment
from blog.models.post import BlogPost, BlogPostTranslation
from blog.tasks import fetch_new_youtube_videos, notify_comment_liked_task
from core.publication import went_live
from core.utils.embeds import youtube_video_ids
from core.utils.tenant_urls import storefront_path
from meili import tasks as meili_tasks
from tenant.celery import dispatch_on_commit

logger = logging.getLogger(__name__)


@receiver(
    post_save,
    sender=BlogPost,
    dispatch_uid="blog.reindex_blog_post_translations",
)
def reindex_blog_post_translations(sender, instance, **kwargs):
    """Reindex a post's translations when the parent BlogPost is saved.

    BlogPostTranslation is the Meilisearch-indexed model, so a change on the
    parent post (notably ``is_published`` flipping) must re-dispatch indexing
    for each translation — otherwise unpublishing a post leaves stale,
    still-searchable documents behind. ``index_document_task`` indexes
    translations that still match ``meili_filter()`` and deletes those that no
    longer do. Mirrors ``product.signals.reindex_product_translations``.
    """
    _reindex_translations(instance)


@receiver(went_live, dispatch_uid="blog.index_post_gone_live")
def index_post_gone_live(sender, instance, **kwargs):
    """A post dated in the future whose date passed: nothing was saved,
    so the post_save receiver above never indexed it."""
    if sender is BlogPost:
        _reindex_translations(instance)


def _reindex_translations(post: BlogPost) -> None:
    if settings.MEILISEARCH.get("OFFLINE", False):
        return

    # A plain query: ``get_meilisearch_queryset()`` carries the likes
    # COUNT join, which every save would run just to collect the pks
    # (the product receiver's G0307 lesson).
    translation_pks = list(
        BlogPostTranslation.objects.filter(master=post).values_list(
            "pk", flat=True
        )
    )
    if not translation_pks:
        return

    for pk in translation_pks:
        dispatch_on_commit(
            meili_tasks.index_document_task,
            kwargs={
                "app_label": "blog",
                "model_name": "blogposttranslation",
                "pk": pk,
            },
        )


@receiver(
    post_save,
    sender=BlogPostTranslation,
    dispatch_uid="blog.fetch_videos_of_saved_post",
)
def fetch_videos_of_saved_post(sender, instance, **kwargs):
    """A saved body that embeds YouTube videos gets their details once the
    save commits (``blog.youtube``), so no save waits for YouTube or fails
    with it. A video taken out of a body is dropped by the daily refresh."""
    video_ids = youtube_video_ids(instance.body)
    if video_ids:
        dispatch_on_commit(
            fetch_new_youtube_videos, kwargs={"video_ids": video_ids}
        )


def _return_to_draft(posts) -> None:
    """Send every published post of *posts*, live or scheduled, back to
    draft, keeping its ``published_at`` date.

    A post is published only with an author and a category
    (``BlogPost.refuse_publication_without_author_or_category``), and
    ``BlogPost.author`` and ``BlogPost.category`` are ``SET_NULL``: left
    published, a live post would answer the storefront without one (its
    schema requires both, so the blog answers 422) and a scheduled one
    would go live without one at its date. Each post is saved, not
    updated in bulk, so a live one leaves search and the caches and is
    announced as gone, as any unpublished post is.
    """
    for post in posts.filter(is_published=True):
        post.is_published = False
        post.save(update_fields=["is_published", "updated_at"])


@receiver(
    pre_delete,
    sender=BlogAuthor,
    dispatch_uid="blog.unpublish_posts_on_author_delete",
)
def unpublish_posts_on_author_delete(sender, instance, **kwargs):
    """A deleted author's published posts return to draft
    (``_return_to_draft``)."""
    _return_to_draft(BlogPost.objects.filter(author=instance))


@receiver(
    pre_delete,
    sender=BlogCategory,
    dispatch_uid="blog.unpublish_posts_on_category_delete",
)
def unpublish_posts_on_category_delete(sender, instance, **kwargs):
    """A deleted category's published posts return to draft
    (``_return_to_draft``). A category deleted with its parent
    (``parent`` is ``CASCADE``) gets its own ``pre_delete``."""
    _return_to_draft(BlogPost.objects.filter(category=instance))


@receiver(
    m2m_changed,
    sender=BlogComment.likes.through,
    dispatch_uid="blog.notify_comment_liked_receiver",
)
def notify_comment_liked_receiver(
    sender, instance, action, reverse, pk_set, **kwargs
):
    if action != "post_add" or reverse or not pk_set:
        return

    user = getattr(instance, "user", None)
    if not user:
        return

    post = getattr(instance, "post", None)
    if not post:
        return

    blog_post_url = storefront_path(
        f"{post.storefront_path}#blog-post-comments"
    )

    dispatch_on_commit(
        notify_comment_liked_task,
        kwargs={
            "comment_id": instance.id,
            "liker_user_ids": list(pk_set),
            "blog_post_url": blog_post_url,
            "comment_owner_id": user.id,
        },
    )
