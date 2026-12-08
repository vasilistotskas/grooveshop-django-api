"""The customer address admin."""

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    RangeDateTimeFilter,
)
from unfold.decorators import display

from admin.base import BaseModelAdmin
from user.models.address import UserAddress


@admin.register(UserAddress)
class UserAddressAdmin(BaseModelAdmin):
    prefetch_translations = ("country__translations",)
    list_display = [
        "address_display",
        "contact_person",
        "location_info",
        "is_main",
        "phone",
        "created_at",
    ]

    list_filter = [
        "is_main",
        "floor",
        "location_type",
        ("country", AutocompleteSelectFilter),
        ("region", AutocompleteSelectFilter),
        ("created_at", RangeDateTimeFilter),
    ]

    search_fields = [
        "user__email",
        "user__username",
        "title",
        "first_name",
        "last_name",
        "street",
        "city",
    ]

    list_select_related = ["user", "country", "region"]
    autocomplete_fields = ("user",)
    readonly_fields = ["id", "created_at", "updated_at"]

    fieldsets = (
        (
            _("Address Owner"),
            {"fields": ("user", "title")},
        ),
        (
            _("Contact Person"),
            {"fields": ("first_name", "last_name")},
        ),
        (
            _("Address Details"),
            {
                "fields": (
                    "street",
                    "street_number",
                    "address_line_2",
                    "city",
                    "zipcode",
                    "country",
                    "region",
                ),
            },
        ),
        (
            _("Additional Information"),
            {
                "fields": ("floor", "location_type", "notes", "is_main"),
            },
        ),
        (
            _("Contact Information"),
            {"fields": ("phone",)},
        ),
        (
            _("System Information"),
            {
                "fields": ("id", "created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    @display(description=_("Address"))
    def address_display(self, obj):
        return f"{obj.title} — {obj.street} {obj.street_number}, {obj.city}"

    @display(description=_("Contact Person"))
    def contact_person(self, obj):
        return f"{obj.first_name} {obj.last_name} ({obj.user.email})"

    @display(description=_("Location"))
    def location_info(self, obj):
        parts = [obj.city]
        if obj.country:
            parts.append(str(obj.country))
        if obj.zipcode:
            parts.append(obj.zipcode)
        return ", ".join(parts)
