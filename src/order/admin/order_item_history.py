from django.contrib import admin
from django.utils.html import format_html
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
from order.admin.variants import ORDER_ITEM_HISTORY_CHANGE_TYPE_VARIANT
from order.models.history import OrderItemHistory
from order.models.item import OrderItem
from order.models.order import Order


@admin.register(OrderItemHistory)
class OrderItemHistoryAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    list_display = [
        "order_item_link",
        "change_type_label",
        "description_display",
        "user_display",
        "created_at",
    ]
    # The first column is a link to another record, and a link inside a link
    # is two links to a browser, one of them empty.
    list_display_links = ["change_type_label"]
    card_columns = (
        "change_type_label",
        "order_item_link",
        "description_display",
        "created_at",
    )
    date_hierarchy = "created_at"
    list_filter = [
        "change_type",
        # AutocompleteSelectFilter — lazy XHR dropdown, no pre-fetch
        # of every OrderItem / UserAccount on changelist load.
        # ``RelatedDropdownFilter`` previously rendered
        # ``OrderItem.__str__`` per option, which reads
        # ``self.product`` + ``self.order`` per row → ×52 product +
        # ×52 order queries on every page load. Requires
        # search_fields on OrderItemAdmin + UserAdmin (both already
        # defined).
        ("order_item", AutocompleteSelectFilter),
        ("user", AutocompleteSelectFilter),
        ("created_at", RangeDateTimeFilter),
    ]
    search_fields = [
        "order_item__id",
        "order_item__order__id",
        "translations__description",
        "user__email",
    ]
    readonly_fields = [
        "order_item",
        "user",
        "change_type",
        "previous_value",
        "new_value",
        "description",
        "created_at",
    ]
    list_select_related = ["order_item", "user"]

    def has_add_permission(self, request):
        # The record is written by what it records, never by hand: every
        # field of it is read-only.
        return False

    change_type_label = choice_label(
        "change_type",
        variants=ORDER_ITEM_HISTORY_CHANGE_TYPE_VARIANT,
        description=_("Change Type"),
    )

    def get_queryset(self, request):
        # ``description_display`` calls ``safe_translation_getter``,
        # which fires one ``OrderItemHistoryTranslation`` query per
        # row without prefetch. With 25 rows on a changelist that's
        # 25 extra queries — visible as the 115q / 191ms SQL on
        # ``/admin/order/orderitemhistory/`` in the prod sweep.
        return super().get_queryset(request).prefetch_related("translations")

    @admin.display(description=_("Order Item"))
    def order_item_link(self, obj):
        return format_html(
            "{} ({})",
            change_link(
                self.admin_site,
                OrderItem,
                obj.order_item_id,
                _("Item #%(id)s") % {"id": obj.order_item_id},
            ),
            change_link(
                self.admin_site,
                Order,
                obj.order_item.order_id,
                _("Order #%(id)s") % {"id": obj.order_item.order_id},
            ),
        )

    @admin.display(description=_("Description"))
    def description_display(self, obj):
        description = obj.safe_translation_getter(
            "description", any_language=True
        ) or _("No description")
        return (
            description[:60] + "..." if len(description) > 60 else description
        )

    @admin.display(description=_("Changed By"))
    def user_display(self, obj):
        if obj.user:
            return obj.user.full_name or obj.user.username
        return _("System")
