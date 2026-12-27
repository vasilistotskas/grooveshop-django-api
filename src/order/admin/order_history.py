from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    RangeDateTimeFilter,
)

from admin.base import BaseModelAdmin
from admin.displays import (
    change_link,
    choice_label,
)
from admin.mixins import IsSuperuserOnlyModelAdmin
from order.admin.variants import ORDER_HISTORY_CHANGE_TYPE_VARIANT
from order.models.history import OrderHistory
from order.models.order import Order


@admin.register(OrderHistory)
class OrderHistoryAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    list_display = [
        "order_link",
        "change_type_label",
        "description_display",
        "user_display",
        "ip_address",
        "created_at",
    ]
    # The first column is a link to another record, and a link inside a link
    # is two links to a browser, one of them empty.
    list_display_links = ["change_type_label"]
    card_columns = (
        "change_type_label",
        "order_link",
        "description_display",
        "created_at",
    )
    date_hierarchy = "created_at"
    list_filter = [
        "change_type",
        ("order", AutocompleteSelectFilter),
        ("user", AutocompleteSelectFilter),
        ("created_at", RangeDateTimeFilter),
    ]
    search_fields = [
        "order__id",
        "translations__description",
        "user__email",
        "user__username",
        "ip_address",
    ]
    readonly_fields = [
        "order",
        "user",
        "change_type",
        "previous_value",
        "new_value",
        "description",
        "ip_address",
        "user_agent",
        "created_at",
    ]
    list_select_related = ["order", "user"]

    def has_add_permission(self, request):
        # The record is written by what it records, never by hand: every
        # field of it is read-only.
        return False

    change_type_label = choice_label(
        "change_type",
        variants=ORDER_HISTORY_CHANGE_TYPE_VARIANT,
        description=_("Change Type"),
    )

    @admin.display(description=_("Order"))
    def order_link(self, obj):
        return change_link(
            self.admin_site,
            Order,
            obj.order_id,
            _("Order #%(id)s") % {"id": obj.order_id},
        )

    @admin.display(description=_("Description"))
    def description_display(self, obj):
        description = obj.safe_translation_getter(
            "description", any_language=True
        ) or _("No description")
        return (
            description[:80] + "..." if len(description) > 80 else description
        )

    @admin.display(description=_("Changed By"))
    def user_display(self, obj):
        if obj.user:
            return obj.user.full_name or obj.user.username
        return _("System")
