"""The blog emails: their types, builders and samples.

The one alert goes to the store's own staff when a comment waits for their
approval (``blog.tasks.send_comment_pending_alert``).
``emails.EmailsConfig`` imports this module at boot.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django import urls
from django.conf import settings
from django.utils.text import Truncator
from django.utils.translation import gettext, gettext_noop
from django.utils.translation import gettext_lazy as _

from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from core.utils.i18n import store_language
from core.utils.tenant_urls import get_tenant_api_base_url
from emails.declare import staff_email
from emails.gates import FeatureGate
from emails.types import RenderEnv
from tenant.credentials import tenant_site_name
from user.models.account import UserAccount

SAMPLE_COMMENT_ID = 4321
SAMPLE_POST_ID = 987

#: How much of a comment the staff alert quotes; the admin page has it all.
COMMENT_ALERT_CHARS = 300


@dataclass(frozen=True, slots=True)
class PendingComment:
    """What the pending-comment alert is about: the comment, and its post's
    title as it was queued. The subject carries the title, and a subject that
    changed between a send and its retry would be a second delivery."""

    comment: BlogComment
    post_title: str


def alert_post_title(comment: BlogComment) -> str:
    """The title the staff alert carries, in the store's language."""
    return comment.post.safe_translation_getter(
        "title", language_code=store_language(), any_language=True
    ) or str(comment.post_id)


def _comment_pending(pending: PendingComment, env: RenderEnv) -> dict[str, Any]:
    comment = pending.comment
    # parler fixes a row's language when it is loaded: state it here.
    comment.set_current_language(env.language)
    content = comment.safe_translation_getter("content", any_language=True)
    return {
        "site": tenant_site_name(),
        "post_title": pending.post_title,
        "commenter": comment.user.staff_label
        if comment.user
        else gettext("Anonymous"),
        "comment": Truncator(content or "").chars(COMMENT_ALERT_CHARS),
        "admin_url": get_tenant_api_base_url()
        + urls.reverse("admin:blog_blogcomment_change", args=[comment.pk]),
    }


def _sample_comment(env: RenderEnv) -> PendingComment:
    comment = BlogComment(
        id=SAMPLE_COMMENT_ID,
        post=BlogPost(id=SAMPLE_POST_ID, slug="sample-post"),
        user=UserAccount(first_name="Maria", last_name="Papadopoulou"),
    )
    for code, _label in settings.LANGUAGES:
        comment.set_current_language(code)
        comment.content = "Thank you, this helped me decide."
    comment.set_current_language(env.language)
    return PendingComment(comment, post_title="How to choose headphones")


staff_email(
    "ops.comment_pending",
    area="ops",
    title=_("Blog comment waiting for approval"),
    description=_(
        "Tells the store's staff that a customer's comment on a blog post "
        "waits for their approval before readers see it."
    ),
    templates="emails/blog/comment_pending",
    subject=gettext_noop(
        "[{site}] Blog comment waiting for approval: {post_title}"
    ),
    build_context=_comment_pending,
    sample=_sample_comment,
    gates=(
        FeatureGate(feature="blog_comments", label=_("Blog comments feature")),
    ),
)
