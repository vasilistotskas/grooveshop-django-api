from django import forms
from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from unfold.widgets import UnfoldAdminSelectWidget

from admin.base import BaseTranslatableAdmin
from blog import icons
from blog.models.category import BlogCategory
from blog.models.post import BlogPost
from builder.errors import STOREFRONT_UNAVAILABLE_MESSAGE
from builder.storefront import Catalogue
from core.storefront import StorefrontUnavailable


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
        help_text=BlogCategory.icon.field.help_text,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["icon"]
        assert isinstance(field, forms.ChoiceField)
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
