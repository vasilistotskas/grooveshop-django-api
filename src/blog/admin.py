from html import unescape

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.html import format_html, strip_tags
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from tinymce.widgets import AdminTinyMCE
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    DropdownFilter,
    RangeDateTimeFilter,
    RangeNumericListFilter,
    SliderNumericFilter,
)
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.settings import get_config
from unfold.widgets import UnfoldAdminSelectWidget

from admin.base import BaseTranslatableAdmin
from admin.bulk import update_each
from admin.displays import change_link, header_two_line
from admin.export import ExportActionMixin
from admin.filters import (
    AnnotatedRangeFilter,
    LikesCountFilter,
    RelatedDropdownFilter,
)
from admin.mixins import FeatureInline
from blog import icons
from blog.models.author import BlogAuthor
from blog.models.category import BlogCategory
from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from blog.models.tag import BlogTag
from builder.errors import STOREFRONT_UNAVAILABLE_MESSAGE
from builder.storefront import Catalogue
from core.storefront import StorefrontUnavailable
from core.utils.sanitize import BLOG_POST_MIDDLE_SLOT, BUILDER_SLOT_ATTR

# ── Local (single-app) variant maps ────────────────────────────────────
# These states are derived (not backed by a TextChoices field), so they
# can't use ``admin.displays.choice_label`` — each gets a small
# ``@display(label=...)`` method instead.

PUBLISH_STATUS_VARIANT: dict[str, str] = {
    "draft": "warning",
    "scheduled": "info",
    "published": "success",
}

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


class PostsCountFilter(RangeNumericListFilter):
    """Over ``posts_count``, which ``BlogTagAdmin`` always annotates."""

    title = _("Posts")
    parameter_name = "posts_count"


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


@admin.register(BlogAuthor)
class BlogAuthorAdmin(BaseTranslatableAdmin):
    # Narrower than the base default — this admin's list_display is
    # only 5 plain columns, no benefit from the full-width layout.
    list_fullwidth = False

    list_display = (
        "author_header",
        "bio_preview",
        "posts_count",
        "total_likes_received",
        "website_link",
    )
    search_fields = (
        "user__email",
        "user__username",
        "user__first_name",
        "user__last_name",
        "translations__bio",
    )
    list_select_related = ["user"]
    autocomplete_fields = ("user",)
    readonly_fields = ["id", "total_likes_received", "posts_count"]

    fieldsets = (
        (
            _("Basic Information"),
            {
                "fields": ("user", "website", "same_as"),
            },
        ),
        (
            _("Biography"),
            {
                "fields": ("bio",),
            },
        ),
        (
            _("Statistics"),
            {
                "fields": ("posts_count", "total_likes_received"),
                "classes": ("collapse",),
            },
        ),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(posts_count_ann=Count("blog_posts", distinct=True))
            .with_engagement()
        )

    @display(description=_("User"), header=True, ordering="user__last_name")
    def author_header(self, obj):
        return header_two_line(
            obj.user.full_name or obj.user.username, obj.user.email
        )

    @admin.display(description=_("Bio"))
    def bio_preview(self, obj):
        # The bio is rich text: preview its words, not its markup or its
        # entities (``&amp;``). The admin template escapes the result.
        bio = obj.safe_translation_getter("bio", any_language=True) or ""
        return Truncator(unescape(strip_tags(bio))).chars(50)

    @admin.display(description=_("Posts"), ordering="posts_count_ann")
    def posts_count(self, obj):
        # Always annotated by ``get_queryset``; a ``getattr`` default
        # would run its COUNT on every row even so.
        return obj.posts_count_ann

    @admin.display(description=_("Total likes received"))
    def total_likes_received(self, obj):
        # The model property, labelled here: a property has no
        # ``short_description``, so the column would show its raw name.
        return obj.total_likes_received

    @admin.display(description=_("Website"))
    def website_link(self, obj):
        if not obj.website:
            return "—"
        return format_html(
            '<a href="{url}" target="_blank" rel="noopener">{url}</a>',
            url=obj.website,
        )


@admin.register(BlogTag)
class BlogTagAdmin(BaseTranslatableAdmin):
    # Narrower than the base default — 4 plain columns.
    list_fullwidth = False

    list_display = (
        "name_display",
        "active",
        "posts_count_display",
        "sort_order",
    )
    list_filter = ("active", PostsCountFilter)
    list_editable = ("active",)
    search_fields = ("translations__name",)
    ordering = ("sort_order",)
    ordering_field = "sort_order"
    hide_ordering_field = True

    fieldsets = (
        (
            _("Tag Information"),
            {
                "fields": ("name", "active"),
            },
        ),
        (
            _("Organization"),
            {
                "fields": ("sort_order",),
            },
        ),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(posts_count=Count("blog_posts", distinct=True))
        )

    @admin.display(description=_("Name"), ordering="translations__name")
    def name_display(self, obj):
        return obj.safe_translation_getter("name", any_language=True) or _(
            "Unnamed Tag"
        )

    @admin.display(description=_("Posts"), ordering="posts_count")
    def posts_count_display(self, obj):
        return obj.posts_count


class BlogCategoryAdminForm(TranslatableModelForm):
    """The category form, with the icon as a choice of the icons the
    store's catalogue offers, each by the editor's name for it in the
    admin's language. A saved icon the builder no longer offers stays a
    choice, so the form keeps it.

    A posted icon is held to ``blog.icons.check_icon``, the API's rule:
    with no catalogue an unchanged icon saves with the rest of the form
    and a changed one is refused, never dropped. A form opened with no
    catalogue shows the saved icon and cannot change it."""

    icon = forms.ChoiceField(
        label=_("Icon"),
        required=False,
        widget=UnfoldAdminSelectWidget,
        help_text=BlogCategory._meta.get_field("icon").help_text,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["icon"]
        saved = self.instance.icon
        # Read once: the choices and ``clean_icon`` share it, so with no
        # storefront an editor waits through one timeout, not two.
        self._catalogue: Catalogue | None
        try:
            self._catalogue = icons.store_catalogue()
        except StorefrontUnavailable:
            self._catalogue = None
        if self._catalogue is None and not self.is_bound:
            field.disabled = True
            field.choices = [(saved, saved or _("No icon"))]
            field.help_text = _(
                "The storefront cannot be reached, so the icons cannot "
                "be listed. Try again in a moment."
            )
            return
        offered = (
            icons.icon_choices(self._catalogue)
            if self._catalogue is not None
            else []
        )
        names = {name for name, _label in offered}
        # The saved icon, and on a posted form the posted one, are choices
        # whatever the catalogue says: ``clean_icon`` decides on them.
        posted = self.data.get(self.add_prefix("icon"), "")
        others = [saved, posted] if self.is_bound else [saved]
        field.choices = [
            ("", _("No icon")),
            *offered,
            *(
                (name, name)
                for name in dict.fromkeys(others)
                if name and name not in names
            ),
        ]

    def _read_catalogue(self) -> Catalogue:
        """The catalogue ``__init__`` read, or its failure again."""
        if self._catalogue is None:
            raise StorefrontUnavailable("unreachable when the form was built")
        return self._catalogue

    def clean_icon(self) -> str:
        value = self.cleaned_data["icon"]
        check = icons.check_icon(
            value, saved=self.instance.icon, catalogue=self._read_catalogue
        )
        match check:
            case icons.IconCheck.UNKNOWN:
                raise forms.ValidationError(
                    icons.UNKNOWN_ICON_MESSAGE, code=icons.IconCheck.UNKNOWN
                )
            case icons.IconCheck.UNAVAILABLE:
                raise forms.ValidationError(
                    STOREFRONT_UNAVAILABLE_MESSAGE,
                    code=icons.IconCheck.UNAVAILABLE,
                )
        return value


@admin.register(BlogCategory)
class BlogCategoryAdmin(BaseTranslatableAdmin):
    form = BlogCategoryAdminForm
    list_filter_sheet = False

    ordering_field = "sort_order"
    hide_ordering_field = True
    list_per_page = 15
    list_display = (
        "category_name",
        "parent_display",
        "posts_count_display",
        "recursive_posts_display",
    )
    list_display_links = ("category_name",)
    list_select_related = ("parent",)
    search_fields = ("translations__name", "translations__description")
    readonly_fields = [
        "id",
        "posts_count_display",
        "recursive_posts_display",
    ]

    fieldsets = (
        (
            _("Category Information"),
            {
                "fields": ("name", "description", "parent"),
            },
        ),
        (
            _("Content"),
            {
                "fields": ("intro_text", "footer_text"),
            },
        ),
        (
            _("SEO"),
            {
                "fields": ("seo_title", "seo_description", "seo_keywords"),
                "classes": ("collapse",),
            },
        ),
        (
            _("URL"),
            {
                "fields": ("slug",),
            },
        ),
        (
            _("Media"),
            {
                "fields": ("image", "icon"),
            },
        ),
        (
            _("Organization"),
            {
                "fields": ("sort_order",),
                "classes": ("collapse",),
            },
        ),
        (
            _("Statistics"),
            {
                "fields": ("posts_count_display", "recursive_posts_display"),
                "classes": ("collapse",),
            },
        ),
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        qs = BlogCategory.objects.add_related_count(
            qs, BlogPost, "category", "posts_cumulative_count", cumulative=True
        )
        qs = BlogCategory.objects.add_related_count(
            qs, BlogPost, "category", "posts_count", cumulative=False
        )
        return qs

    def get_prepopulated_fields(self, request, obj=None):
        return {
            "slug": ("name",),
        }

    @admin.display(description=_("Name"), ordering="translations__name")
    def category_name(self, obj):
        return (
            obj.safe_translation_getter("name", any_language=True)
            or f"#{obj.pk}"
        )

    @admin.display(description=_("Parent"))
    def parent_display(self, obj):
        if not obj.parent_id:
            return "—"
        return (
            obj.parent.safe_translation_getter("name", any_language=True)
            or f"#{obj.parent_id}"
        )

    @admin.display(description=_("Direct Posts"))
    def posts_count_display(self, obj):
        return getattr(obj, "posts_count", 0)

    @admin.display(description=_("Total Posts (Tree)"))
    def recursive_posts_display(self, obj):
        return getattr(obj, "posts_cumulative_count", 0)


class BlogPostBodyTinyMCE(AdminTinyMCE):
    """TinyMCE widget for ``BlogPostTranslation.body`` with the button
    that places the inside-the-article section marker."""

    BUTTON_NAME = "blog_slot_marker"
    SETUP_FN = "grooveshopBlogSlotSetup"

    @staticmethod
    def content_style() -> str:
        """The placeholder's style, painted from the admin palette.

        The style lives inside TinyMCE's iframe, where Unfold's CSS
        variables do not exist, so the values come from
        ``UNFOLD["COLORS"]["primary"]``. Border 600 on the page's white,
        and text 800 on the 50 background (9:1 with the shipped palette,
        above WCAG AA's 4.5:1 for the 0.875rem semibold label).
        """
        primary = get_config()["COLORS"]["primary"]
        selector = f'div[{BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"]'
        return (
            f"{selector} {{"
            " display: flex; align-items: center; justify-content: center;"
            " min-height: 2.5rem; margin: 1rem 0; padding: 0.5rem 1rem;"
            f" border: 2px dashed {primary['600']}; border-radius: 0.375rem;"
            f" background: {primary['50']}; color: {primary['800']};"
            " font-size: 0.875rem; font-weight: 600;"
            " user-select: none; cursor: default;"
            " }"
            f" {selector}::before {{"
            " content: var(--gs-blog-slot-label,"
            ' "Place of the inside-the-article section");'
            " }"
        )

    def __init__(self, content_language=None, attrs=None, mce_attrs=None):
        merged = dict(mce_attrs or {})
        base_toolbar = settings.TINYMCE_DEFAULT_CONFIG.get("toolbar", "")
        merged.setdefault("toolbar", f"{base_toolbar} | {self.BUTTON_NAME}")
        merged.setdefault("setup", self.SETUP_FN)
        base_style = settings.TINYMCE_DEFAULT_CONFIG.get("content_style", "")
        merged.setdefault(
            "content_style",
            f"{base_style}\n{self.content_style()}".strip(),
        )
        super().__init__(
            content_language=content_language, attrs=attrs, mce_attrs=merged
        )

    def _media(self):
        return forms.Media(js=["admin/js/tinymce_blog_slot.js"]) + super().media

    media = property(_media)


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
    list_filter = (
        "featured",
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
    autocomplete_fields = ["category", "author", "tags"]
    readonly_fields = [
        "id",
        "view_count",
        "created_at",
        "updated_at",
        "engagement_display",
        "seo_score",
    ]
    filter_horizontal = ["tags"]
    actions = [
        "mark_as_featured",
        "unmark_as_featured",
        "publish_posts",
        "unpublish_posts",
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

    inlines = [BlogCommentInline]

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
        if not obj.is_published:
            return "draft", _("Draft")
        if obj.published_at and obj.published_at > timezone.now():
            return "scheduled", _("Scheduled")
        return "published", _("Published")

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
