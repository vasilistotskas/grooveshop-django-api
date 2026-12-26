from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import (
    DropdownFilter,
    RangeDateTimeFilter,
    SliderNumericFilter,
)
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseTranslatableAdmin
from admin.bulk import update_each
from admin.displays import header_two_line
from admin.export import ExportActionMixin
from admin.filters import (
    AnnotatedRangeFilter,
    LikesCountFilter,
    RelatedDropdownFilter,
)
from admin.mixins import FeatureInline
from blog.admin.body import BlogPostBodyTinyMCE
from blog.admin.quiz import BlogQuizQuestionInline
from blog.admin.status import PUBLISH_STATUS_VARIANT, publish_state
from blog.enum import BlogPostLevel
from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from blog.models.series import BlogSeries

SEO_SCORE_VARIANT: dict[str, str] = {
    "poor": "danger",
    "fair": "warning",
    "good": "success",
}


class CommentsCountFilter(AnnotatedRangeFilter):
    title = _("Comments")
    parameter_name = "comments_count"

    def annotate(self, queryset):
        return queryset.with_comments_count(approved_only=True)


class TagsCountFilter(AnnotatedRangeFilter):
    title = _("Tags")
    parameter_name = "tags_count"

    def annotate(self, queryset):
        return queryset.with_tags_count(active_only=True)


class PublishStatusFilter(DropdownFilter):
    title = _("Publish Status")
    parameter_name = "publish_status"

    def lookups(self, request, model_admin):
        return [
            ("published", _("Published")),
            ("draft", _("Draft")),
            ("scheduled", _("Scheduled")),
        ]

    def queryset(self, request, queryset):
        if self.value() == "published":
            return queryset.filter(
                is_published=True, published_at__lte=timezone.now()
            )
        elif self.value() == "draft":
            return queryset.filter(is_published=False)
        elif self.value() == "scheduled":
            return queryset.scheduled()
        return queryset


class BlogCommentInline(FeatureInline, TabularInline):
    feature = "blog_comments"
    model = BlogComment
    extra = 0
    fields = ("user", "content_preview", "approved", "created_at")
    autocomplete_fields = ("user",)
    readonly_fields = ("content_preview", "created_at")
    show_change_link = True

    tab = True

    @admin.display(description=_("Content Preview"))
    def content_preview(self, obj):
        content = (
            obj.safe_translation_getter("content", any_language=True) or ""
        )
        return content[:50] + "..." if len(content) > 50 else content


@admin.register(BlogPost)
class BlogPostAdmin(ExportActionMixin, BaseTranslatableAdmin):
    list_horizontal_scrollbar_top = False

    prefetch_translations = ("category__translations",)
    list_display = (
        "title_display",
        "category_display",
        "author_header",
        "featured",
        "publish_status_label",
        "engagement_display",
        "published_at",
    )
    card_columns = (
        "title_display",
        "publish_status_label",
        "published_at",
        "featured",
    )
    list_filter = (
        "featured",
        "level",
        ("series", RelatedDropdownFilter),
        PublishStatusFilter,
        ("published_at", RangeDateTimeFilter),
        ("created_at", RangeDateTimeFilter),
        ("category", RelatedDropdownFilter),
        ("author", RelatedDropdownFilter),
        ("tags", RelatedDropdownFilter),
        ("view_count", SliderNumericFilter),
        LikesCountFilter,
        CommentsCountFilter,
        TagsCountFilter,
    )
    list_editable = ("featured",)
    search_fields = (
        "translations__title",
        "translations__subtitle",
        "slug",
        "translations__body",
        "author__user__email",
        "author__user__username",
    )
    search_help_text = _(
        "Search by title, subtitle, slug, body, or author email/username."
    )
    autocomplete_fields = ["category", "author", "tags", "series"]
    readonly_fields = [
        "id",
        "view_count",
        "created_at",
        "updated_at",
        "engagement_display",
        "seo_score",
        # Changed by dragging on the series page: a form that posted it
        # would post the order of when it was opened.
        "series_position",
    ]
    filter_horizontal = ["tags"]
    actions = [
        "mark_as_featured",
        "unmark_as_featured",
        "publish_posts",
        "unpublish_posts",
        "set_level_easy",
        "set_level_medium",
        "set_level_advanced",
        "clear_level",
        "reset_view_count",
        "export_csv",
        "export_xml",
    ]
    date_hierarchy = "published_at"
    list_select_related = ["category", "author", "author__user"]

    fieldsets = (
        (
            _("Content"),
            {
                "classes": ("tab",),
                "fields": (
                    "title",
                    "subtitle",
                    "body",
                    "image",
                ),
            },
        ),
        (
            _("Publishing"),
            {
                "classes": ("tab",),
                "fields": (
                    "slug",
                    "category",
                    "tags",
                    "author",
                    "featured",
                    "level",
                    "series",
                    "series_position",
                    "is_published",
                    "published_at",
                ),
            },
        ),
        (
            _("SEO"),
            {
                "classes": ("tab",),
                "fields": (
                    "seo_title",
                    "seo_description",
                    "seo_keywords",
                    "seo_score",
                ),
            },
        ),
        (
            _("Statistics"),
            {
                "classes": ("tab",),
                "fields": (
                    "view_count",
                    "engagement_display",
                    "id",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )

    inlines = [BlogQuizQuestionInline, BlogCommentInline]

    def lock_first(self, request, pk) -> None:
        """The series' page saves the series and then its posts, and so does
        ``BlogPost.place_in_series``."""
        series = {
            BlogPost.objects.filter(pk=pk)
            .values_list("series_id", flat=True)
            .first()
        }
        if (chosen := request.POST.get("series", "")).isdecimal():
            series.add(int(chosen))
        list(
            BlogSeries.objects.select_for_update()
            .filter(pk__in=series - {None})
            .order_by("pk")
            .values_list("pk", flat=True)
        )

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "body":
            kwargs["widget"] = BlogPostBodyTinyMCE()
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .with_likes_count()
            .with_comments_count()
            .with_tags_count()
        )

    @admin.display(description=_("Title"), ordering="translations__title")
    def title_display(self, obj):
        return obj.safe_translation_getter("title", any_language=True) or _(
            "Untitled"
        )

    @admin.display(description=_("Category"))
    def category_display(self, obj):
        if not obj.category:
            return "—"
        return (
            obj.category.safe_translation_getter("name", any_language=True)
            or "—"
        )

    @display(description=_("Author"), header=True)
    def author_header(self, obj):
        if not obj.author:
            return header_two_line(str(_("No author")))
        user = obj.author.user
        return header_two_line(user.full_name or user.username, user.email)

    @display(description=_("Status"), label=PUBLISH_STATUS_VARIANT)
    def publish_status_label(self, obj):
        return publish_state(obj)

    @admin.display(description=_("Engagement"))
    def engagement_display(self, obj):
        return _("%(likes)d likes, %(comments)d comments, %(views)d views") % {
            "likes": obj.likes_count,
            "comments": obj.comments_count,
            "views": obj.view_count,
        }

    @display(description=_("SEO Score"), label=SEO_SCORE_VARIANT)
    def seo_score(self, obj):
        score = 0
        title = obj.safe_translation_getter("title", any_language=True) or ""
        subtitle = (
            obj.safe_translation_getter("subtitle", any_language=True) or ""
        )

        if 10 < len(title) < 60:
            score += 25
        if subtitle:
            score += 25
        if obj.image:
            score += 25
        if obj.tags.exists():
            score += 25

        if score >= 75:
            return "good", f"{score}%"
        if score >= 50:
            return "fair", f"{score}%"
        return "poor", f"{score}%"

    def get_prepopulated_fields(self, request, obj=None):
        return {
            "slug": ("title",),
        }

    @action(
        description=_("Mark selected posts as featured"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="star",
    )
    @transaction.atomic
    def mark_as_featured(self, request, queryset):
        updated = update_each(queryset, featured=True)
        self.message_user(
            request,
            _("%(count)d posts were successfully marked as featured.")
            % {"count": updated},
        )

    @action(
        description=_("Remove featured mark from selected posts"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="star_border",
    )
    @transaction.atomic
    def unmark_as_featured(self, request, queryset):
        updated = update_each(queryset, featured=False)
        self.message_user(
            request,
            _("%(count)d posts were successfully unmarked as featured.")
            % {"count": updated},
        )

    @action(
        description=_("Publish selected posts"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="publish",
    )
    @transaction.atomic
    def publish_posts(self, request, queryset):
        # Only drafts move: a scheduled post keeps its date (publishing it
        # now would discard the schedule) and a live post keeps the date it
        # went live on.
        scheduled = queryset.scheduled().count()
        drafts = queryset.filter(is_published=False)
        # Without an author and a category a post cannot go live
        # (``BlogPost.refuse_publication_without_author_or_category``).
        incomplete = drafts.filter(
            Q(author__isnull=True) | Q(category__isnull=True)
        ).count()
        updated = update_each(
            drafts.filter(author__isnull=False, category__isnull=False),
            is_published=True,
            published_at=timezone.now(),
        )
        if incomplete:
            self.message_user(
                request,
                _(
                    "%(count)d posts have no author or no category and were "
                    "left as drafts. Open each one and set them first."
                )
                % {"count": incomplete},
                messages.WARNING,
            )
        self.message_user(
            request,
            _("%(count)d posts were successfully published.")
            % {"count": updated},
        )
        if scheduled:
            self.message_user(
                request,
                _(
                    "%(count)d scheduled posts were left scheduled. Open a "
                    "scheduled post and change its Published At date to "
                    "publish it now."
                )
                % {"count": scheduled},
                messages.WARNING,
            )

    @action(
        description=_("Unpublish selected posts"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="unpublished",
    )
    @transaction.atomic
    def unpublish_posts(self, request, queryset):
        updated = update_each(queryset, is_published=False)
        self.message_user(
            request,
            _("%(count)d posts were successfully unpublished.")
            % {"count": updated},
        )

    def _set_level(self, request, queryset, level):
        updated = update_each(queryset, level=level)
        self.message_user(
            request,
            _("The level changed on %(count)d posts.") % {"count": updated},
        )

    @action(
        description=_("Set level: Easy"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="signal_cellular_alt_1_bar",
    )
    @transaction.atomic
    def set_level_easy(self, request, queryset):
        self._set_level(request, queryset, BlogPostLevel.EASY)

    @action(
        description=_("Set level: Medium"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="signal_cellular_alt_2_bar",
    )
    @transaction.atomic
    def set_level_medium(self, request, queryset):
        self._set_level(request, queryset, BlogPostLevel.MEDIUM)

    @action(
        description=_("Set level: Advanced"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="signal_cellular_alt",
    )
    @transaction.atomic
    def set_level_advanced(self, request, queryset):
        self._set_level(request, queryset, BlogPostLevel.ADVANCED)

    @action(
        description=_("Remove the level"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="signal_cellular_off",
    )
    @transaction.atomic
    def clear_level(self, request, queryset):
        self._set_level(request, queryset, None)

    @action(
        description=_("Reset view count to zero"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="visibility_off",
    )
    def reset_view_count(self, request, queryset):
        updated = queryset.update(view_count=0)
        self.message_user(
            request,
            _("View count reset to zero for %(count)d posts.")
            % {"count": updated},
        )
