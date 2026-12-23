from django.contrib import admin
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import RangeDateTimeFilter

from admin.base import BaseModelAdmin
from admin.search import fold
from product.models.manufacturer import (
    MANUFACTURER_FIELDS,
    RESPONSIBLE_FIELDS,
    Manufacturer,
)
from product.safety import store_contact
from tenant import legal_identity


@admin.register(Manufacturer)
class ManufacturerAdmin(BaseModelAdmin):
    """Who makes the store's products. A brand or a product points here;
    the product page shows the details."""

    list_display = ("manufacturer_name", "responsible_name", "created_at")
    search_fields = ["name", "responsible_name"]
    list_filter = [
        "is_store",
        ("created_at", RangeDateTimeFilter),
    ]
    readonly_fields = ("id", "store_details", "created_at", "updated_at")

    fieldsets = (
        (
            _("Manufacturer"),
            {
                "fields": ("is_store", *MANUFACTURER_FIELDS),
                "description": _(
                    "For the goods the European product safety rules cover, "
                    "the product page shows who makes the product and how "
                    "to reach them. Food, feed, medicines, living plants and "
                    "animals, plant protection products and antiques are not "
                    "covered. The details are on the product or its "
                    "packaging. Set the manufacturer on the brand, or on a "
                    "single product."
                ),
            },
        ),
        (
            _("Responsible person in the European Union"),
            {
                "fields": ("established_in_eu", *RESPONSIBLE_FIELDS),
                "description": _(
                    "Only for a manufacturer outside the European Union."
                ),
            },
        ),
        (
            _("System Information"),
            {
                "fields": ("id", "created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None or not obj.is_store:
            return fieldsets
        return [
            (_("Shown on the product pages"), {"fields": ("store_details",)}),
            *fieldsets,
        ]

    def get_search_results(self, request, queryset, search_term):
        """The store's own row holds no name, so it is found by what it is
        called here and by the store's legal name."""
        results, may_have_duplicates = super().get_search_results(
            request, queryset, search_term
        )
        term = fold(search_term.strip())
        if term and any(term in fold(name) for name in self._store_names()):
            results = results | queryset.filter(is_store=True)
        return results, may_have_duplicates

    @staticmethod
    def _store_names() -> tuple[str, ...]:
        identity = legal_identity.merchant_legal_identity()
        return (
            str(Manufacturer(is_store=True)),
            str(Manufacturer._meta.get_field("is_store").verbose_name),
            str(identity["name"]),
            str(identity["distinctive_title"]),
        )

    @admin.display(description=_("Name"), ordering="name")
    def manufacturer_name(self, obj):
        return obj.name or str(obj)

    @admin.display(description=_("Your business details"))
    def store_details(self, obj):
        """What the product pages show for the store now, and what its
        legal identity still lacks for it."""
        contact = store_contact()
        shown = (
            format_html_join(
                "",
                '<div class="whitespace-pre-line">{}</div>',
                (
                    (value,)
                    for value in (
                        contact.name,
                        contact.postal_address,
                        contact.email,
                    )
                    if value
                ),
            )
            if contact
            else ""
        )
        missing = legal_identity.missing_manufacturer_fields()
        if not missing:
            return shown
        return format_html(
            "{}<div>{}</div>",
            shown,
            _(
                "The product pages do not show all your details yet. "
                "Missing from the store settings: %(fields)s."
            )
            % {
                "fields": ", ".join(
                    str(legal_identity.IDENTITY_FIELD_LABELS[field])
                    for field in missing
                )
            },
        )
