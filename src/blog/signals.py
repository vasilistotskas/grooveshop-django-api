import logging

from django.conf import settings
from django.db.models.signals import m2m_changed, post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone

from blog.models import BlogAuthor, BlogCategory, BlogComment
from blog.models.post import BlogPost, BlogPostTranslation
from blog.tasks import notify_comment_liked_task
from core.publication import went_live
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
    pre_delete,
    sender=BlogAuthor,
    dispatch_uid="blog.unschedule_posts_on_author_delete",
)
def unschedule_posts_on_author_delete(sender, instance, **kwargs):
    """Return scheduled posts of a deleted author to drafts, keeping their
    ``published_at`` date.

    ``BlogPost.author`` is ``SET_NULL`` and ``BlogPost.objects.published()``
    does not check it, so a scheduled post would otherwise go live without an
    author at its date. Live posts stay untouched. A queryset ``.update()`` is
    enough: a scheduled post is not in Meilisearch (``meili_filter`` indexes
    live posts only) or IndexNow, and deleting the author already invalidates
    the blog cache surface.
    """
    BlogPost.objects.scheduled().filter(author=instance).update(
        is_published=False, updated_at=timezone.now()
    )


@receiver(
    pre_delete,
    sender=BlogCategory,
    dispatch_uid="blog.unschedule_posts_on_category_delete",
)
def unschedule_posts_on_category_delete(sender, instance, **kwargs):
    """Return scheduled posts of a deleted category to drafts, keeping their
    ``published_at`` date.

    Same invariant as ``unschedule_posts_on_author_delete`` for
    ``BlogPost.category`` (also ``SET_NULL``).
    """
    BlogPost.objects.scheduled().filter(category=instance).update(
        is_published=False, updated_at=timezone.now()
    )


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
