"""The blog emails: their types, builders and samples.

The one alert goes to the store's own staff when a comment waits for their
approval (``blog.tasks.send_comment_pending_alert``).
``emails.EmailsConfig`` imports this module at boot.
"""

from __future__ import annotations

from typing import Any

from django import urls
from django.conf import settings
from django.utils.text import Truncator
from django.utils.translation import gettext, gettext_noop
from django.utils.translation import gettext_lazy as _

from blog.models.comment import BlogComment
from blog.models.post import BlogPost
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


def _comment_pending(comment: BlogComment, env: RenderEnv) -> dict[str, Any]:
    # parler fixes a row's language when it is loaded: state it here.
    comment.set_current_language(env.language)
    comment.post.set_current_language(env.language)
    content = comment.safe_translation_getter("content", any_language=True)
    return {
        "site": tenant_site_name(),
        "post_title": comment.post.safe_translation_getter(
            "title", any_language=True
        )
        or str(comment.post_id),
        "commenter": comment.user.staff_label
        if comment.user
        else gettext("Anonymous"),
        "comment": Truncator(content or "").chars(COMMENT_ALERT_CHARS),
        "admin_url": get_tenant_api_base_url()
        + urls.reverse("admin:blog_blogcomment_change", args=[comment.pk]),
    }


def _sample_comment(env: RenderEnv) -> BlogComment:
    post = BlogPost(id=SAMPLE_POST_ID, slug="sample-post")
    comment = BlogComment(
        id=SAMPLE_COMMENT_ID,
        post=post,
        user=UserAccount(first_name="Maria", last_name="Papadopoulou"),
    )
    for code, _label in settings.LANGUAGES:
        post.set_current_language(code)
        post.title = "How to choose headphones"
        comment.set_current_language(code)
        comment.content = "Thank you, this helped me decide."
    post.set_current_language(env.language)
    comment.set_current_language(env.language)
    return comment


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
