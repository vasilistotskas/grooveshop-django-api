"""The ACS inlines: the tracking history on the shipment's page and the
shipment on the order's."""

from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.admin import StackedInline, TabularInline

from admin.displays import change_link
from shipping.admin_locks import DestinationLockedForm
from shipping_acs.models import (
    AcsShipment,
    AcsTrackingEvent,
)


class AcsTrackingEventInline(TabularInline):
    """Read-only event history on the AcsShipment change page."""

    model = AcsTrackingEvent
    extra = 0
    can_delete = False
    per_page = 15
    fields = (
        "event_time",
        "checkpoint_action",
        "checkpoint_location",
        "notes",
        "received_at",
    )
    readonly_fields = fields
    ordering = ("-event_time",)
    tab = True

    def has_add_permission(self, request, obj=None):
        return False


class AcsShipmentOrderInline(StackedInline):
    """Inline showing the ACS shipment on the Order change page."""

    model = AcsShipment
    form = DestinationLockedForm
    extra = 0
    can_delete = False
    max_num = 1
    tab = True
    verbose_name = _("ACS Shipment")
    verbose_name_plural = _("ACS Shipment")

    fieldsets = (
        (
            _("Voucher"),
            {
                "fields": (
                    "voucher_no",
                    "shipment_state",
                    "delivery_date",
                    "last_event_at",
                    "last_polled_at",
                    "diagnostics_link",
                ),
            },
        ),
        (
            _("Destination"),
            {
                "fields": (
                    "delivery_kind",
                    "station_destination",
                    "station_destination_external_id",
                    "station_branch_destination",
                ),
            },
        ),
        (
            _("Parcel"),
            {
                "fields": (
                    "weight_grams",
                    "item_quantity",
                    "charge_type",
                    "cod_amount",
                    "cod_payment_way",
                    "delivery_products",
                ),
                "classes": ("collapse",),
            },
        ),
    )
    readonly_fields = (
        "voucher_no",
        "shipment_state",
        "delivery_date",
        "last_event_at",
        "last_polled_at",
        "diagnostics_link",
    )

    @admin.display(description=_("Diagnostics"))
    def diagnostics_link(self, obj: AcsShipment) -> str:
        """The shipment's own page, whose Diagnostics tab holds the
        timeline (label, pickup-list runs, tracking, ACS calls)."""
        if not obj.pk:
            return "-"
        return change_link(
            self.admin_site,
            AcsShipment,
            obj.pk,
            _("Open the shipment timeline"),
        )

    def has_add_permission(self, request, obj=None):
        # Created at order-creation time by CheckoutService — never spawn
        # one manually from the Order page.
        return False
