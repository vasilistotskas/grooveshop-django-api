"""Where a post stands for shoppers, as the post and series pages show it."""

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from blog.models.post import BlogPost

PUBLISH_STATUS_VARIANT: dict[str, str] = {
    "draft": "warning",
    "scheduled": "info",
    "published": "success",
}


def publish_state(post: BlogPost) -> tuple[str, StrOrPromise]:
    if not post.is_published:
        return "draft", _("Draft")
    if post.published_at and post.published_at > timezone.now():
        return "scheduled", _("Scheduled")
    return "published", _("Published")
