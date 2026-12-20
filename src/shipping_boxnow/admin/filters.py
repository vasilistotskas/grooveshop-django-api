"""The BOX NOW shipment list filters."""

import logging

from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import DropdownFilter

from shipping_boxnow.enum.parcel_state import BoxNowParcelState

logger = logging.getLogger(__name__)


class BoxNowParcelStateBadgeFilter(DropdownFilter):
    """
    Groups parcel states into broad operational categories so the admin
    can quickly filter without knowing every individual state value.
    """

    title = _("Parcel State Group")
    parameter_name = "parcel_state_group"

    def lookups(self, request, model_admin):
        return [
            ("active", _("Active (Pending / In transit)")),
            ("ready_for_pickup", _("Ready for Pickup")),
            ("completed", _("Completed")),
            (
                "problematic",
                _("Problematic (Returned / Expired / Canceled / Lost)"),
            ),
        ]

    def queryset(self, request, queryset):
        filter_value = self.value()

        match filter_value:
            case "active":
                filter_kwargs = {
                    "parcel_state__in": [
                        BoxNowParcelState.PENDING_CREATION,
                        BoxNowParcelState.NEW,
                        BoxNowParcelState.IN_DEPOT,
                        BoxNowParcelState.ACCEPTED_TO_LOCKER,
                        BoxNowParcelState.ACCEPTED_FOR_RETURN,
                    ]
                }
            case "ready_for_pickup":
                filter_kwargs = {
                    "parcel_state": BoxNowParcelState.FINAL_DESTINATION
                }
            case "completed":
                filter_kwargs = {"parcel_state": BoxNowParcelState.DELIVERED}
            case "problematic":
                filter_kwargs = {
                    "parcel_state__in": [
                        BoxNowParcelState.RETURNED,
                        BoxNowParcelState.EXPIRED,
                        BoxNowParcelState.CANCELED,
                        BoxNowParcelState.LOST,
                        BoxNowParcelState.MISSING,
                    ]
                }
            case _:
                return queryset

        return queryset.filter(**filter_kwargs)
