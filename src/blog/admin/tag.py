from django.contrib import admin
from django.db.models import Count
from django.utils.translation import gettext_lazy as _

from admin.base import BaseTranslatableAdmin
from admin.filters import NumberRangeListFilter
from blog.models.tag import BlogTag


class PostsCountFilter(NumberRangeListFilter):
    """Over ``posts_count``, which ``BlogTagAdmin`` always annotates."""

    title = _("Posts")
    parameter_name = "posts_count"
    whole_numbers = True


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
    ordering = ("sort_order", "pk")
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
