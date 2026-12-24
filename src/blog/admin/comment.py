from django.contrib import admin
from django.db import transaction
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    RangeDateTimeFilter,
)
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseTranslatableAdmin
from admin.bulk import update_each
from admin.displays import change_link, header_two_line
from blog.models.comment import BlogComment
from blog.models.post import BlogPost


@admin.register(BlogComment)
class BlogCommentAdmin(BaseTranslatableAdmin):
    list_per_page = 30
    list_display = (
        "content_preview",
        "user_header",
        "post_link",
        "approved",
        "engagement_display",
        "created_at",
    )
    list_display_links = ("content_preview",)
    date_hierarchy = "created_at"
    search_fields = (
        "user__email",
        "user__username",
        "user__first_name",
        "user__last_name",
        "post__translations__title",
        "post__translations__subtitle",
        "translations__content",
    )
    list_filter = (
        "approved",
        ("created_at", RangeDateTimeFilter),
        ("post", AutocompleteSelectFilter),
        ("user", AutocompleteSelectFilter),
    )
    list_select_related = ["post", "user", "parent"]
    list_editable = ("approved",)
    # Nested comments read top-to-bottom in tree order so the
    # indentation in ``content_preview`` reflects the reply structure.
    ordering = ("tree_id", "lft")
    actions = [
        "approve_comments",
        "unapprove_comments",
        "mark_as_spam",
    ]

    fieldsets = (
        (
            _("Comment Content"),
            {
                "fields": ("content",),
            },
        ),
        (
            _("Relations"),
            {
                "fields": ("post", "user", "parent"),
            },
        ),
        (
            _("Moderation"),
            {
                "fields": ("approved",),
            },
        ),
        (
            _("Engagement"),
            {
                "fields": ("engagement_display",),
                "classes": ("collapse",),
            },
        ),
    )

    autocomplete_fields = ("post", "user")
    readonly_fields = ["engagement_display"]

    def get_queryset(self, request):
        """Engagement counts (``with_engagement``: one subquery each,
        read by the model's ``likes_count``/``replies_count``)."""
        return (
            super()
            .get_queryset(request)
            .select_related("post", "user", "parent")
            .prefetch_related("translations", "post__translations")
            .with_engagement()
        )

    @admin.display(description=_("Content"))
    def content_preview(self, obj):
        content = (
            obj.safe_translation_getter("content", any_language=True) or ""
        )
        preview = content[:50] + "..." if len(content) > 50 else content
        indent = " " * (obj.level * 4)
        return f"{indent}{preview}"

    @display(description=_("User"), header=True)
    def user_header(self, obj):
        if not obj.user:
            return header_two_line(str(_("Anonymous")))
        return header_two_line(
            obj.user.full_name or obj.user.username, obj.user.email
        )

    @admin.display(description=_("Post"))
    def post_link(self, obj):
        if not obj.post:
            return "—"
        title = obj.post.safe_translation_getter(
            "title", any_language=True
        ) or _("Post %(id)s") % {"id": obj.post_id}
        return change_link(
            self.admin_site, BlogPost, obj.post_id, Truncator(title).chars(33)
        )

    @admin.display(description=_("Engagement"))
    def engagement_display(self, obj):
        return _("%(likes)d likes, %(replies)d replies") % {
            "likes": obj.likes_count,
            "replies": obj.replies_count,
        }

    @action(
        description=_("Approve selected comments"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
    )
    @transaction.atomic
    def approve_comments(self, request, queryset):
        updated = update_each(queryset, approved=True)
        self.message_user(
            request,
            _("%(count)d comments were successfully approved.")
            % {"count": updated},
        )

    @action(
        description=_("Unapprove selected comments"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="cancel",
    )
    @transaction.atomic
    def unapprove_comments(self, request, queryset):
        updated = update_each(queryset, approved=False)
        self.message_user(
            request,
            _("%(count)d comments were successfully unapproved.")
            % {"count": updated},
        )

    @action(
        description=_("Mark as spam and delete"),
        permissions=["delete"],
        variant=ActionVariant.DANGER,
        icon="report",
    )
    def mark_as_spam(self, request, queryset):
        # BlogComment is an MPTT tree: a bulk queryset.delete() removes rows
        # but leaves lft/rght gaps, corrupting the tree. Capture the affected
        # tree ids first, delete (CASCADE removes each spam node's subtree),
        # then rebuild each affected tree's bookkeeping from the surviving
        # parent pointers (G0049).
        tree_ids = list(queryset.values_list("tree_id", flat=True).distinct())
        count = queryset.count()
        queryset.delete()
        for tree_id in tree_ids:
            BlogComment.objects.partial_rebuild(tree_id)
        self.message_user(
            request,
            _("%(count)d comments were marked as spam and deleted.")
            % {"count": count},
        )
