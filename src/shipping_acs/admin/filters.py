"""The list filters of the ACS admins."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    DropdownFilter,
)

from shipping_acs.attention import (
    stale_shipment_q,
    unattributed_payout_q,
    unremitted_cod_shipments,
    unresolved_unrecognised_voucher_q,
    voucher_hold_in_force_q,
    voucher_request_held_q,
    voucher_request_unknown_q,
)


class LabelPrintedFilter(DropdownFilter):
    """ "Not printed" is the pre-flight view for the 16:30 manifest run:
    ACS rejects a pickup list that contains any unprinted voucher, so
    this is where you find them first."""

    title = _("Label")
    parameter_name = "label_printed"

    def lookups(self, request, model_admin):
        return [("yes", _("Printed")), ("no", _("Not printed"))]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.filter(label_printed_at__isnull=False)
            case "no":
                return queryset.filter(label_printed_at__isnull=True)
            case _:
                return queryset


class NeedsAttentionFilter(DropdownFilter):
    """The parcels the alert emails and the dashboard's "Needs attention"
    counters are about, by the same rules
    (:mod:`shipping_acs.attention`)."""

    title = _("Needs attention")
    parameter_name = "attention"

    def lookups(self, request, model_admin):
        return [
            ("stale", _("Stale: no tracking movement or never created")),
            (
                "voucher_unknown",
                _("Voucher request with an unknown outcome"),
            ),
            (
                "voucher_held",
                _("Voucher request held while ACS is failing"),
            ),
            ("unremitted_cod", _("Delivered COD never paid out by ACS")),
        ]

    def queryset(self, request, queryset):
        match self.value():
            case "stale":
                return queryset.filter(stale_shipment_q())
            case "voucher_unknown":
                return queryset.filter(voucher_request_unknown_q())
            case "voucher_held":
                return queryset.filter(voucher_request_held_q())
            case "unremitted_cod":
                return queryset.filter(
                    pk__in=unremitted_cod_shipments().values("pk")
                )
            case _:
                return queryset


class UnattributedPayoutFilter(DropdownFilter):
    """Payouts that tie to none of the store's shipments and that nobody
    has reconciled: exactly what the dashboard counter counts."""

    title = _("Shipment")
    parameter_name = "unattributed"

    def lookups(self, request, model_admin):
        return [("yes", _("Matches no shipment, not reconciled"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(unattributed_payout_q())
        return queryset


class ReconciledPayoutFilter(DropdownFilter):
    """Whether staff have reconciled the payout."""

    title = _("Reconciliation")
    parameter_name = "reconciled"

    def lookups(self, request, model_admin):
        return [("yes", _("Reconciled")), ("no", _("Not reconciled"))]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.filter(reconciled_at__isnull=False)
            case "no":
                return queryset.filter(reconciled_at__isnull=True)
            case _:
                return queryset


class UnrecognisedVoucherResolvedFilter(DropdownFilter):
    """Open vouchers are what the dashboard counter counts, by the same
    ``Q`` (:func:`shipping_acs.attention.unresolved_unrecognised_voucher_q`)."""

    title = _("Resolution")
    parameter_name = "resolved"

    def lookups(self, request, model_admin):
        return [("no", _("Not resolved")), ("yes", _("Resolved"))]

    def queryset(self, request, queryset):
        match self.value():
            case "no":
                return queryset.filter(unresolved_unrecognised_voucher_q())
            case "yes":
                return queryset.exclude(unresolved_unrecognised_voucher_q())
            case _:
                return queryset


class VoucherHoldInForceFilter(DropdownFilter):
    """The hold in force is what the dashboard row counts, by the same
    ``Q`` (:func:`shipping_acs.attention.voucher_hold_in_force_q`)."""

    title = _("In force")
    parameter_name = "in_force"

    def lookups(self, request, model_admin):
        return [("yes", _("In force")), ("no", _("Ended"))]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.filter(voucher_hold_in_force_q())
            case "no":
                return queryset.exclude(voucher_hold_in_force_q())
            case _:
                return queryset
