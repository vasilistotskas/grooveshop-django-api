from django import forms
from django.contrib import admin
from django.db.models import Count
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from unfold.admin import TabularInline
from unfold.decorators import display

from admin.base import BaseTranslatableAdmin
from blog.admin.status import PUBLISH_STATUS_VARIANT, publish_state
from blog.models.post import BlogPost
from blog.models.series import BlogSeries


class SeriesPartForm(forms.ModelForm):
    """One post on the series page: only its place changes, by dragging."""

    class Meta:
        model = BlogPost
        fields = ("series_position",)

    def _get_validation_exclusions(self):
        # Two dragged posts swap places, and each row checked against the
        # saved rows would refuse the swap. The database checks the pairs
        # once, at commit (``blog_post_series_position_uniq`` is deferred).
        return {*super()._get_validation_exclusions(), "series_position"}


class BlogSeriesPartInline(TabularInline):
    model = BlogPost
    form = SeriesPartForm
    fields = ("part_title", "part_status", "series_position")
    readonly_fields = ("part_title", "part_status")
    ordering = ("series_position",)
    ordering_field = "series_position"
    hide_ordering_field = True
    hide_title = True
    show_change_link = True
    can_delete = False
    extra = 0
    verbose_name_plural = _("Posts in this series")

    def has_add_permission(self, request, obj=None):
        # A post joins a series on its own page.
        return False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("author__user")
            .prefetch_related("translations")
        )

    @admin.display(description=_("Title"))
    def part_title(self, obj):
        return obj.safe_translation_getter("title", any_language=True) or _(
            "Untitled"
        )

    @display(description=_("Status"), label=PUBLISH_STATUS_VARIANT)
    def part_status(self, obj):
        return publish_state(obj)


class BlogSeriesAdminForm(TranslatableModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A part's page shows the series' name.
        self.fields["name"].required = True


@admin.register(BlogSeries)
class BlogSeriesAdmin(BaseTranslatableAdmin):
    form = BlogSeriesAdminForm
    list_fullwidth = False
    list_display = ("name_display", "posts_count_display")
    search_fields = ("translations__name",)
    fieldsets = ((_("Series"), {"fields": ("name",)}),)
    inlines = [BlogSeriesPartInline]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(posts_count=Count("posts", distinct=True))
        )

    @admin.display(description=_("Name"), ordering="translations__name")
    def name_display(self, obj):
        return str(obj)

    @admin.display(description=_("Posts"), ordering="posts_count")
    def posts_count_display(self, obj):
        return obj.posts_count
