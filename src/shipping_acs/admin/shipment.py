"""The ACS shipment admin: its inlines, actions and the voucher-check message."""

from __future__ import annotations

from django import urls
from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from unfold.admin import StackedInline, TabularInline
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.displays import SHIPMENT_STATE_VARIANT, change_link, choice_label
from admin.responses import hx_redirect
from order.models.order import Order
from shipping.admin_locks import DestinationLockedForm, OrderRowLockedAdmin
from shipping.departure import (
    NO_VOUCHER_AFTER_LEAVING,
    has_left,
    voucher_notice,
)
from shipping_acs import voucher_hold
from shipping_acs.admin.filters import LabelPrintedFilter, NeedsAttentionFilter
from shipping_acs.admin.forms import (
    AdoptVoucherForm,
    CancelVoucherForm,
    CodReceivedOutsideAcsForm,
    RequestVoucherAgainForm,
)
from shipping_acs.attention import (
    needs_no_voucher,
    voucher_request_unknown,
)
from shipping_acs.diagnostics import shipment_timeline
from shipping_acs.enum.shipment_state import TERMINAL_STATES, AcsShipmentState
from shipping_acs.exceptions import (
    AcsCodSettlementError,
    AcsError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.models import (
    AcsShipment,
    AcsTrackingEvent,
)
from shipping_acs.services.cod import AcsCod
from shipping_acs.services.documents import AcsDocuments
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.pickup_lists import AcsPickupLists
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from shipping_acs.tasks import tracking as tracking_tasks
from shipping_acs.tasks import vouchers as voucher_tasks
from tenant import celery as tenant_celery


def voucher_check_message(shipment: AcsShipment) -> str:
    """What staff do with a shipment whose voucher request has an unknown
    outcome, by the shared rule (:func:`shipping_acs.attention.needs_no_voucher`): close it, or adopt / request again."""
    if needs_no_voucher(shipment):
        message = _(
            "The last voucher request for order #%(order)s may have reached "
            "ACS without an answer, and the order no longer needs a voucher. "
            "If ACS holds one, delete it there, then use “No voucher needed: "
            "close” on the shipment."
        )
    elif has_left(shipment.order):
        message = _(
            "The last voucher request for order #%(order)s may have reached "
            "ACS without an answer, and the order has already shipped. If its "
            "parcel left under a voucher that ACS holds, use “Adopt ACS "
            "voucher” on the shipment. If not, delete the voucher at ACS and "
            "use “No voucher needed: close”."
        )
    else:
        message = _(
            "The last voucher request for order #%(order)s may have reached "
            "ACS without an answer, so ACS may already hold a voucher for it. "
            "Check the ACS portal, then use “Adopt ACS voucher” or “No "
            "voucher at ACS: request again” on the shipment."
        )
    return str(message % {"order": shipment.order_id})


def back_to_changelist(model_admin):
    """Return the response every URL-backed unfold action owes Django.

    ``actions_row``, ``actions_list`` and ``actions_detail`` are
    registered as real URLs (``unfold`` ModelAdmin.get_urls), and
    ``@action`` hands the decorated method's return value straight to
    Django. An action that falls off the end therefore returns ``None``
    and Django raises "didn't return an HttpResponse" — the button does
    its work and *then* 500s, so the operator sees a server error and no
    confirmation of an action that actually ran.

    ``actions_submit_line`` is exempt: it is invoked from
    ``save_model``, not routed as a URL.
    """
    opts = model_admin.model._meta
    return hx_redirect(
        urls.reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist")
    )


def local_time(moment) -> str:
    """``moment`` in the store's time zone, as the admin writes dates."""
    return date_format(timezone.localtime(moment), "SHORT_DATETIME_FORMAT")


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


@admin.register(AcsShipment)
class AcsShipmentAdmin(OrderRowLockedAdmin, BaseModelAdmin):
    form = DestinationLockedForm
    order_field = "order"
    list_display = (
        "voucher_no",
        "order_link",
        "shipment_state_label",
        "delivery_kind",
        "pickup_list",
        "label_printed_at",
        "last_polled_at",
    )
    date_hierarchy = "created_at"
    list_filter = (
        "shipment_state",
        "delivery_kind",
        LabelPrintedFilter,
        NeedsAttentionFilter,
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("voucher_no", "order__id", "order__email")
    autocomplete_fields = ("order",)
    readonly_fields = (
        "voucher_no",
        "voucher_request",
        "voucher_request_unknown_at",
        "voucher_request_held_at",
        "shipment_state",
        "label_printed_at",
        "last_polled_at",
        "next_poll_at",
        "tracking_unknown_since",
        "last_event_at",
        "stale_alert_sent",
        "delivery_date",
        "delivery_flag",
        "returned_flag",
        "raw_shipment_status",
        "cod_received_outside_acs_at",
        "cod_received_outside_acs_by",
        "cod_received_outside_acs_note",
        "metadata",
        "diagnostics_timeline",
        "created_at",
        "updated_at",
    )
    fieldsets = (
        (
            _("Shipment"),
            {
                "classes": ("tab",),
                "fields": (
                    "order",
                    "voucher_no",
                    "voucher_request",
                    "voucher_request_unknown_at",
                    "voucher_request_held_at",
                    "shipment_state",
                    "delivery_kind",
                    "pickup_list",
                    "label_printed_at",
                    "cancel_requested_at",
                    "arrival_notified_at",
                ),
            },
        ),
        (
            _("Destination"),
            {
                "classes": ("tab",),
                "fields": (
                    "station_destination",
                    "station_destination_external_id",
                    "station_branch_destination",
                ),
            },
        ),
        (
            _("Parcel & COD"),
            {
                "classes": ("tab",),
                "fields": (
                    "weight_grams",
                    "item_quantity",
                    "charge_type",
                    "cod_amount",
                    "cod_payment_way",
                    "delivery_products",
                    "cod_received_outside_acs_at",
                    "cod_received_outside_acs_by",
                    "cod_received_outside_acs_note",
                ),
            },
        ),
        (
            _("Tracking"),
            {
                "classes": ("tab",),
                "fields": (
                    "last_polled_at",
                    "next_poll_at",
                    "tracking_unknown_since",
                    "last_event_at",
                    "stale_alert_sent",
                    "delivery_date",
                    "delivery_flag",
                    "returned_flag",
                    "raw_shipment_status",
                ),
            },
        ),
        (
            _("Diagnostics"),
            {
                "classes": ("tab",),
                "fields": (
                    "diagnostics_timeline",
                    "metadata",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )
    inlines = [AcsTrackingEventInline]
    # Changelist-level, and deliberately on the SHIPMENT admin rather
    # than AcsPickupListAdmin: that one is IsSuperuserOnlyModelAdmin, so
    # the merchant who prints the labels cannot open it. This is the
    # page they already work on, next to the "not printed" filter.
    actions_list = ["issue_pickup_list_now"]
    actions_row = ["repoll_tracking", "issue_voucher_now"]
    actions_detail = [
        "adopt_voucher",
        "replace_voucher",
        "request_voucher_again",
        "close_voucher_request",
        "record_cod_received_outside_acs",
        "cancel_voucher_only",
    ]
    actions = [
        "bulk_print_labels",
        "bulk_repoll_tracking",
        "retire_shipments",
    ]
    list_select_related = ("order", "pickup_list")

    shipment_state_label = choice_label(
        "shipment_state",
        variants=SHIPMENT_STATE_VARIANT,
        description=_("State"),
    )

    @action(
        description=_("Print labels for selected shipments"),
        permissions=["change"],
        icon="print",
        variant=ActionVariant.PRIMARY,
    )
    def bulk_print_labels(self, request, queryset):
        """Download one merged PDF of the selected shipments' labels.

        ACS refuses the whole daily manifest while any voucher on it is
        unprinted, so the operation that unblocks a pickup list is
        "print everything outstanding" — and until this action existed
        that meant opening each order in turn, which is how a voucher
        gets missed. Pair it with the ``Label printed at``/``empty``
        filter on this changelist to select exactly the unprinted ones.

        This action always stamps ``label_printed_at``; a staff member's
        single download does too unless the store turned
        ``ACS_SINGLE_DOWNLOAD_MARKS_PRINTED`` off.
        """
        shipments = list(queryset.order_by("order_id"))
        pdf_bytes, failures, unmarked = AcsDocuments.fetch_labels_pdf(shipments)

        if unmarked:
            self.message_user(
                request,
                _(
                    "These vouchers are in the file but could not be marked "
                    "as printed: %(vouchers)s"
                )
                % {"vouchers": ", ".join(unmarked)},
                messages.WARNING,
            )

        for failure in failures:
            self.message_user(
                request,
                _(
                    "Could not print voucher %(voucher)s (order #%(order)s): "
                    "%(error)s"
                )
                % {
                    "voucher": failure["voucher_no"] or "—",
                    "order": failure["order_id"],
                    "error": failure["error"],
                },
                messages.ERROR,
            )

        if not pdf_bytes:
            # Every selected voucher failed; the per-failure messages
            # above already say which and why. Returning None leaves the
            # admin on the changelist with those errors displayed.
            return None

        if failures:
            self.message_user(
                request,
                _(
                    "Printed %(ok)d of %(total)d selected label(s); "
                    "%(failed)d could not be fetched."
                )
                % {
                    "ok": len(shipments) - len(failures),
                    "total": len(shipments),
                    "failed": len(failures),
                },
                messages.WARNING,
            )

        filename = f"acs-labels-{timezone.localdate().isoformat()}.pdf"
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = str(len(pdf_bytes))
        return response

    @action(
        description=_("Re-poll tracking for selected shipments"),
        permissions=["change"],
        icon="refresh",
        variant=ActionVariant.INFO,
    )
    def bulk_repoll_tracking(self, request, queryset):
        """Fan out a poll task per selected shipment.

        Useful when several shipments are stuck on a stale state —
        ACS doesn't push, we poll. We dispatch one Celery task per
        shipment instead of making the admin block on N HTTP calls.
        """

        count = 0
        for shipment_id in queryset.values_list("id", flat=True):
            tracking_tasks.poll_acs_tracking_one.delay(int(shipment_id))
            count += 1
        self.message_user(
            request,
            _("Dispatched tracking poll for %(count)d shipment(s).")
            % {"count": count},
            messages.INFO,
        )

    @action(
        description=str(
            _("Retire selected shipments (mark CANCELED, stop polling)")
        ),
        permissions=["change"],
        icon="block",
        variant=ActionVariant.DANGER,
    )
    def retire_shipments(self, request, queryset):
        """Locally mark dead shipments CANCELED so the poller skips them.

        For vouchers ACS will never advance again (never handed over,
        or stuck with no resolution) — the target of the stale-shipment
        alert email. Local bookkeeping only: it does NOT call
        ``ACS_Delete_Voucher`` and does NOT touch the order. Already-
        terminal rows are skipped. Per-object ``save()`` (not
        ``.update()``) so simple-history records who retired what.
        """
        retired = 0
        for shipment in queryset.exclude(shipment_state__in=TERMINAL_STATES):
            shipment.shipment_state = AcsShipmentState.CANCELED
            shipment._change_reason = "Retired via admin action"
            shipment.save(update_fields=["shipment_state"])
            retired += 1
        self.message_user(
            request,
            _("Retired %(count)d shipment(s) — polling stops for them.")
            % {"count": retired},
            messages.WARNING,
        )

    @admin.display(description=_("Voucher request"))
    def voucher_request(self, obj):
        return voucher_notice(obj) if obj.pk else "-"

    @admin.display(description=_("Timeline"))
    def diagnostics_timeline(self, obj: AcsShipment) -> str:
        """Voucher, label, pickup-list runs, tracking and the last ACS
        calls for this voucher, oldest first."""
        if not obj.pk:
            return "-"
        entries = shipment_timeline(obj)
        return format_html(
            '<ul class="space-y-1">{}</ul>',
            format_html_join(
                "",
                "<li><time>{}</time> — <strong>{}</strong>: {}</li>",
                (
                    (
                        timezone.localtime(entry.at).strftime("%Y-%m-%d %H:%M"),
                        entry.kind,
                        entry.text,
                    )
                    for entry in entries
                ),
            ),
        )

    @admin.display(description=_("Order"))
    def order_link(self, obj: AcsShipment) -> str:
        return change_link(
            self.admin_site, Order, obj.order_id, f"#{obj.order_id}"
        )

    @action(
        description=_("Issue ACS pickup list now"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        dialog=ActionDialog(
            title=_("Issue the ACS pickup list"),
            description=_(
                "Issues today's ACS pickup list now, without waiting for the "
                "daily run. ACS refuses it while a voucher on it is unprinted."
            ),
        ),
    )
    def issue_pickup_list_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Re-run the daily manifest without waiting for 16:30.

        ACS rejects the whole pickup list when any voucher on it is
        unprinted, and its API has no voucher-list parameter, so a
        single late order blocks every other parcel that day. Printing
        the missing label clears it in seconds — this is the button that
        turns that into a same-day fix instead of a wait until tomorrow.
        """
        changelist = back_to_changelist(self)
        try:
            pickup_list = AcsPickupLists.issue_daily_pickup_list(
                issued_by_id=request.user.id
                if request.user.is_authenticated
                else None
            )
        except AcsError as exc:
            # Surface ACS's own words: they name what has to be printed.
            self.message_user(
                request,
                _("ACS did not issue the pickup list: %(err)s")
                % {"err": str(exc)},
                messages.ERROR,
            )
            return changelist

        if pickup_list is None:
            self.message_user(
                request,
                _("No vouchers are waiting for a pickup list."),
                messages.INFO,
            )
            return changelist

        self.message_user(
            request,
            _("Pickup list %(no)s issued for %(n)s voucher(s).")
            % {
                "no": pickup_list.pickup_list_no,
                "n": pickup_list.voucher_count,
            },
            messages.SUCCESS,
        )
        return changelist

    @action(
        description=_("Re-poll ACS tracking"),
        permissions=["change"],
        variant=ActionVariant.INFO,
        dialog=ActionDialog(
            title=_("Re-poll ACS tracking"),
            description=_(
                "Asks ACS for this parcel's latest tracking checkpoints now."
            ),
        ),
    )
    def repoll_tracking(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        tracking_tasks.poll_acs_tracking_one.delay(
            AcsShipment.objects.get(pk=object_id).pk
        )
        messages.info(request, _("Tracking poll dispatched."))
        return back_to_changelist(self)

    @action(
        description=_("Record COD received outside ACS"),
        permissions=["change"],
        icon="payments",
        dialog=ActionDialog(
            title=_("Record COD received outside ACS"),
            description=_(
                "Use only when the merchant confirms the cash on delivery "
                "reached them by a route ACS never reported. It stops the "
                "unremitted-COD alert for this parcel and marks the order "
                "paid if it is not already. ACS's own payout records are "
                "not touched."
            ),
            form_class=CodReceivedOutsideAcsForm,
        ),
    )
    def record_cod_received_outside_acs(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        shipment = AcsShipment.objects.get(pk=object_id)
        try:
            AcsCod.record_cod_received_outside_acs(
                shipment,
                user=request.user,
                note=form.cleaned_data["note"],
            )
        except AcsCodSettlementError as exc:
            # The service names the exact reason (not COD, not delivered,
            # ACS already paid, already recorded): say it verbatim.
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(
                request,
                _("COD recorded as received outside ACS."),
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:shipping_acs_acsshipment_change",
                    args=[object_id],
                ),
            }
        )

    @action(
        description=_("Cancel ACS voucher"),
        permissions=["change"],
        icon="cancel",
        variant=ActionVariant.DANGER,
        dialog=ActionDialog(
            title=_("Cancel the ACS voucher"),
            description=_(
                "Cancels only the voucher at ACS; the order stays as it "
                "is. Use it when the parcel data changed (a new address) "
                "and then press “Issue ACS voucher now” for a fresh one. "
                "ACS refuses a voucher already on an issued pickup list."
            ),
            form_class=CancelVoucherForm,
        ),
    )
    def cancel_voucher_only(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        shipment = AcsShipment.objects.get(pk=object_id)
        if shipment.shipment_state == AcsShipmentState.CANCELED:
            self.message_user(
                request,
                _("The voucher is already cancelled."),
                messages.WARNING,
            )
        else:
            try:
                AcsVoucherRepairs.cancel_voucher(
                    shipment,
                    reason=form.cleaned_data["reason"] or "admin cancel",
                )
            except AcsError as exc:
                # Names the cause (already on a pickup list, ACS refused).
                self.message_user(request, str(exc), messages.ERROR)
            else:
                self.message_user(
                    request,
                    _("The ACS voucher was cancelled."),
                    messages.SUCCESS,
                )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:shipping_acs_acsshipment_change",
                    args=[object_id],
                ),
            }
        )

    @staticmethod
    def _back_to_shipment(object_id) -> HttpResponse:
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:shipping_acs_acsshipment_change",
                    args=[object_id],
                ),
            }
        )

    @action(
        description=_("Adopt ACS voucher"),
        permissions=["change"],
        icon="link",
        dialog=ActionDialog(
            title=_("Adopt the voucher ACS holds for this order"),
            description=_(
                "Use only when the last voucher request has an unknown "
                "outcome and you found its voucher in the ACS portal. ACS "
                "must confirm the number; no new voucher is requested."
            ),
            form_class=AdoptVoucherForm,
        ),
    )
    def adopt_voucher(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        shipment = AcsShipment.objects.get(pk=object_id)
        try:
            AcsVoucherRepairs.adopt_voucher(
                shipment,
                form.cleaned_data["voucher_no"],
                user=request.user,
                confirmed_by_hand=form.cleaned_data["confirmed_by_hand"],
            )
        except AcsError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(
                request,
                _("Voucher %(voucher)s adopted.")
                % {"voucher": form.cleaned_data["voucher_no"]},
                messages.SUCCESS,
            )
        return self._back_to_shipment(object_id)

    @action(
        description=_("Replace with a portal voucher"),
        permissions=["change"],
        icon="swap_horiz",
        dialog=ActionDialog(
            title=_("Replace with a portal voucher"),
            description=_(
                "Use when staff shipped the parcel under a voucher made in "
                "the ACS portal instead of the voucher this shipment holds. "
                "The shipment switches to the portal voucher and asks ACS to "
                "delete our unused voucher; if ACS does not, it is listed "
                "among the vouchers matching no order. Allowed only while our "
                "voucher is unused (on no pickup list and with no tracking "
                "movement yet)."
            ),
            form_class=AdoptVoucherForm,
        ),
    )
    def replace_voucher(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        shipment = AcsShipment.objects.get(pk=object_id)
        try:
            replaced = AcsVoucherRepairs.replace_voucher(
                shipment,
                form.cleaned_data["voucher_no"],
                user=request.user,
                confirmed_by_hand=form.cleaned_data["confirmed_by_hand"],
            )
        except AcsError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            replaced_history = (replaced.metadata or {}).get(
                "replaced_vouchers"
            ) or []
            last_replaced = (
                replaced_history[-1]
                if replaced_history and isinstance(replaced_history[-1], dict)
                else {}
            )
            old_voucher = last_replaced.get("voucher_no") or ""
            self.message_user(
                request,
                _("Voucher %(old)s replaced with %(new)s.")
                % {
                    "old": old_voucher,
                    "new": replaced.voucher_no,
                },
                messages.SUCCESS,
            )
        return self._back_to_shipment(object_id)

    @action(
        description=_("No voucher at ACS: request again"),
        permissions=["change"],
        icon="refresh",
        variant=ActionVariant.WARNING,
        dialog=ActionDialog(
            title=_("Request a voucher again"),
            description=_(
                "Use only when the last voucher request has an unknown "
                "outcome and the ACS portal shows no voucher for this "
                "order. If ACS did make one, this creates a second "
                "voucher."
            ),
            form_class=RequestVoucherAgainForm,
        ),
    )
    def request_voucher_again(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        shipment = AcsShipment.objects.get(pk=object_id)
        try:
            AcsMintClaims.request_voucher_again(
                shipment, user=request.user, note=form.cleaned_data["note"]
            )
        except AcsError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(
                request,
                _("A new voucher request was queued."),
                messages.SUCCESS,
            )
        return self._back_to_shipment(object_id)

    @action(
        description=_("No voucher needed: close"),
        permissions=["change"],
        icon="block",
        dialog=ActionDialog(
            title=_("Close the voucher check"),
            description=_(
                "Use it when the order no longer needs a voucher (the order "
                "or its shipment is canceled, or the order was sent another "
                "way). Nothing is sent to ACS. If ACS holds the lost voucher, "
                "delete it there and say so."
            ),
            form_class=RequestVoucherAgainForm,
        ),
    )
    def close_voucher_request(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        shipment = AcsShipment.objects.get(pk=object_id)
        try:
            AcsMintClaims.close_voucher_request(
                shipment, user=request.user, note=form.cleaned_data["note"]
            )
        except AcsError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(
                request, _("The voucher check was closed."), messages.SUCCESS
            )
        return self._back_to_shipment(object_id)

    @action(
        description=_("Issue ACS voucher now"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        dialog=ActionDialog(
            title=_("Issue the ACS voucher"),
            description=_(
                "Creates an ACS voucher for this shipment now. A cancelled "
                "voucher is reset and a new one is issued."
            ),
        ),
    )
    def issue_voucher_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        try:
            shipment = AcsShipment.objects.get(pk=object_id)
        except AcsShipment.DoesNotExist:
            messages.error(request, _("Shipment not found."))
            return back_to_changelist(self)

        # The mint itself refuses an order that ships nothing
        # (``ShipmentNotNeededError``) and an unpaid online order
        # (``ShipmentAwaitingPaymentError``) in
        # ``AcsVoucherMinting.create_voucher_for_order``, but it runs in a
        # Celery task, so its refusal never reaches this page. Say so
        # here, before resetting anything, instead of reporting a
        # dispatch that is bound to be refused.
        if shipment.order.ships_nothing:
            messages.error(
                request,
                _(
                    "Order #%(order)s is canceled or its payment was refunded "
                    "in full — a voucher would ship an order nobody pays for."
                )
                % {"order": shipment.order_id},
            )
            return back_to_changelist(self)
        if shipment.order.awaits_online_payment:
            messages.error(
                request,
                _(
                    "Order #%(order)s has not been paid yet — the voucher "
                    "is issued automatically once the online payment is "
                    "confirmed."
                )
                % {"order": shipment.order_id},
            )
            return back_to_changelist(self)

        # The mint refuses it too (``AcsVoucherRequestUnknownError``), but
        # in a Celery task whose refusal never reaches this page.
        if voucher_request_unknown(shipment):
            messages.error(request, voucher_check_message(shipment))
            return back_to_changelist(self)
        # As it does an order that left (``OrderAlreadyLeftError``).
        if has_left(shipment.order):
            messages.error(request, str(NO_VOUCHER_AFTER_LEAVING))
            return back_to_changelist(self)

        # A CANCELED shipment keeps its (now-deleted) voucher_no, which
        # makes the mint task short-circuit and return the dead voucher.
        # Reset it first so a fresh voucher is issued — ACS supports the
        # delete → re-create reissue flow.
        if shipment.shipment_state == AcsShipmentState.CANCELED:
            try:
                AcsVoucherRepairs.reset_shipment_for_remint(shipment)
            except AcsVoucherRequestUnknownError:
                # The reset found the last request's outcome unknown,
                # recorded it and reset nothing: nothing is queued.
                shipment.refresh_from_db()
                messages.error(request, voucher_check_message(shipment))
                return back_to_changelist(self)
            except Exception as exc:
                messages.error(
                    request,
                    _("Cannot reset shipment for re-mint: %(err)s")
                    % {"err": str(exc)},
                )
                return back_to_changelist(self)
            messages.info(
                request,
                _("Cancelled shipment reset — minting a fresh voucher."),
            )

        # The mint holds the request (``AcsVoucherRequestHeldError``) in a
        # Celery task whose answer never reaches this page, so the page
        # says what the mint's own rule says at the press, read before
        # the task can run: ``holding``, not ``in_force``. A hold that
        # lets one request go and has the turn free does not hold this
        # request; it is the one sent. The state can still change before
        # the task reaches its slot; either way the request is sent by
        # itself, now or once ACS answers again.
        hold = voucher_hold.holding()
        tenant_celery.dispatch_on_commit(
            voucher_tasks.create_acs_voucher_for_order, [shipment.order_id]
        )
        if hold is not None:
            messages.warning(
                request,
                _(
                    "ACS voucher requests are held since %(since)s because "
                    "ACS is failing. This one is sent automatically once ACS "
                    "answers again."
                )
                % {"since": local_time(hold.started_at)},
            )
        else:
            messages.info(request, _("Voucher creation task dispatched."))
        return back_to_changelist(self)
