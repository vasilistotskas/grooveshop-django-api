from html import unescape

from django.contrib import admin
from django.db.models import Count
from django.utils.html import format_html, strip_tags
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _
from unfold.decorators import display

from admin.base import BaseTranslatableAdmin
from admin.displays import header_two_line
from blog.models.author import BlogAuthor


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
