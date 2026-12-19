import logging

from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.admin import StackedInline, TabularInline
from unfold.contrib.filters.admin import (
    DropdownFilter,
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.displays import SHIPMENT_STATE_VARIANT, change_link, choice_label
from admin.mixins import IsSuperuserOnlyModelAdmin
from admin.responses import hx_redirect
from order.models.order import Order
from shipping.admin_locks import DestinationLockedForm, OrderRowLockedAdmin
from shipping.services import ShippingService
from shipping_boxnow import tasks as boxnow_tasks
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.locks import writing_lockers
from shipping_boxnow.models import (
    BoxNowLocker,
    BoxNowParcelEvent,
    BoxNowShipment,
)
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.claims import BoxNowMintClaims
from shipping_boxnow.services.labels import BoxNowLabels
from shipping_boxnow.services.lockers import BoxNowLockers
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)


# ── Inline ─────────────────────────────────────────────────────────────────


class BoxNowParcelEventInline(TabularInline):
    model = BoxNowParcelEvent
    extra = 0
    can_delete = False
    per_page = 15
    fields = (
        "event_time",
        "event_type",
        "parcel_state",
        "display_name",
        "postal_code",
        "additional_information",
        "received_at",
    )
    readonly_fields = fields
    ordering = ("-event_time",)
    tab = True

    def has_add_permission(self, request, obj=None):
        return False


class BoxNowShipmentOrderInline(StackedInline):
    """Inline for the OneToOne ``BoxNowShipment`` on the Order change page.

    Why this is here and not on ``BoxNowShipmentAdmin``:
        Admins handling support tickets land on the Order page first.
        Showing the BoxNow voucher / locker / parcel state inline saves
        them an extra navigation hop and makes the stage-testing
        workflow (manually setting ``locker_external_id`` to ``4`` per
        BoxNow's email) one click away.

    Locker is editable (stage workaround); ``parcel_id``,
    ``delivery_request_id``, and ``parcel_state`` are managed by the
    Celery task / webhook handler and stay read-only.
    """

    model = BoxNowShipment
    form = DestinationLockedForm
    extra = 0
    can_delete = False
    max_num = 1
    tab = True
    verbose_name = _("BoxNow Shipment")
    verbose_name_plural = _("BoxNow Shipment")

    fieldsets = (
        (
            _("BoxNow Identifiers"),
            {
                "fields": (
                    "parcel_id",
                    "delivery_request_id",
                    "parcel_state",
                    "last_event_at",
                ),
            },
        ),
        (
            _("Locker"),
            {
                "fields": (
                    "locker_external_id",
                    "locker",
                    "compartment_size",
                    "weight_grams",
                ),
                "description": _(
                    "Set ``Locker External ID`` to ``4`` for stage "
                    "testing per BoxNow's onboarding email."
                ),
            },
        ),
        (
            _("Payment & Returns"),
            {
                "fields": (
                    "payment_mode",
                    "amount_to_be_collected",
                    "allow_return",
                ),
                "classes": ("collapse",),
            },
        ),
    )
    readonly_fields = (
        "parcel_id",
        "delivery_request_id",
        "parcel_state",
        "last_event_at",
    )

    def has_add_permission(self, request, obj=None):
        # The shipment row is created at order-creation time by
        # CheckoutService — admins should never spawn one manually.
        return False


# ── Filters ────────────────────────────────────────────────────────────────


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


# ── BoxNowShipment admin ────────────────────────────────────────────────────


@admin.register(BoxNowShipment)
class BoxNowShipmentAdmin(OrderRowLockedAdmin, BaseModelAdmin):
    form = DestinationLockedForm
    order_field = "order"

    # Actions that only read: a GET may run them.
    read_actions = frozenset({"download_voucher_action"})

    list_display = (
        "parcel_id_display",
        "parcel_state_label",
        "locker_external_id",
        "order_link",
        "compartment_size",
        "created_at",
    )
    list_filter = (
        BoxNowParcelStateBadgeFilter,
        "parcel_state",
        "payment_mode",
        "compartment_size",
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = (
        "parcel_id",
        "delivery_request_id",
        "locker_external_id",
        "order__email",
        "order__id",
    )
    autocomplete_fields = ("order",)
    readonly_fields = (
        "uuid",
        "delivery_request_id",
        "parcel_id",
        # parcel_state is carrier-managed via the webhook state machine
        # (which also syncs Order status + writes history). Editing it
        # directly in admin would desync those, so it is read-only here —
        # matching the inline (G0057).
        "parcel_state",
        "label_url",
        "metadata",
        "created_at",
        "updated_at",
        "last_event_at",
        "cancel_requested_at",
    )
    fieldsets = (
        (
            _("BoxNow Identifiers"),
            {
                "fields": (
                    "uuid",
                    "delivery_request_id",
                    "parcel_id",
                    "label_url",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Order & Locker"),
            {
                "fields": (
                    "order",
                    "locker",
                    "locker_external_id",
                ),
                "classes": ("tab",),
                "description": _(
                    "Edit 'Locker External ID' directly to override the "
                    "locker for stage testing (e.g. set to '4' per BoxNow's "
                    "stage instructions)."
                ),
            },
        ),
        (
            _("Shipment Configuration"),
            {
                "fields": (
                    "parcel_state",
                    "compartment_size",
                    "weight_grams",
                    "payment_mode",
                    "amount_to_be_collected",
                    "allow_return",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Timestamps"),
            {
                "fields": (
                    "created_at",
                    "updated_at",
                    "last_event_at",
                    "cancel_requested_at",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Diagnostics"),
            {
                "fields": ("metadata",),
                "classes": ("tab",),
            },
        ),
    )
    inlines = [BoxNowParcelEventInline]
    actions = ["cancel_parcels", "resync_label", "download_labels_zip"]
    actions_detail = [
        "download_voucher_action",
        "create_parcel_action",
        "cancel_parcel_action",
        "release_delivery_lock_action",
    ]
    list_select_related = ["order", "locker"]
    date_hierarchy = "created_at"

    parcel_state_label = choice_label(
        "parcel_state",
        variants=SHIPMENT_STATE_VARIANT,
        description=_("State"),
    )

    # ── List display helpers ────────────────────────────────────────

    @admin.display(description=_("Voucher"))
    def parcel_id_display(self, obj):
        return obj.parcel_id or "—"

    @admin.display(description=_("Order"))
    def order_link(self, obj):
        return change_link(
            self.admin_site, Order, obj.order_id, f"#{obj.order_id}"
        )

    # ── List (bulk) actions ─────────────────────────────────────────

    @action(
        description=_("Cancel parcels via BoxNow API"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
    )
    def cancel_parcels(self, request, queryset):
        success_count = 0
        skipped = 0

        for shipment in queryset:
            if not BoxNowCancellation.can_cancel_shipment(shipment):
                skipped += 1
                continue
            try:
                BoxNowCancellation.cancel_shipment(
                    shipment, reason="admin bulk cancel"
                )
                success_count += 1
            except Exception as exc:
                logger.exception(
                    "Admin cancel_parcels failed for shipment %s",
                    shipment.pk,
                )
                messages.error(
                    request,
                    _("Failed to cancel parcel %(parcel_id)s: %(err)s")
                    % {
                        "parcel_id": shipment.parcel_id or shipment.pk,
                        "err": str(exc),
                    },
                )

        if success_count:
            messages.success(
                request,
                _("%(count)d parcel(s) canceled successfully.")
                % {"count": success_count},
            )
        if skipped:
            messages.warning(
                request,
                _(
                    "%(count)d shipment(s) skipped — only parcels in "
                    "'new' state can be canceled via BoxNow API."
                )
                % {"count": skipped},
            )

    @action(
        description=_("Re-fetch label URL from BoxNow"),
        permissions=["view"],
        variant=ActionVariant.INFO,
        icon="download",
    )
    def resync_label(self, request, queryset):
        success_count = 0
        error_count = 0

        for shipment in queryset.exclude(parcel_id__isnull=True):
            try:
                BoxNowLabels.fetch_label_bytes(shipment)
                success_count += 1
            except Exception as exc:
                logger.exception(
                    "Admin resync_label failed for shipment %s",
                    shipment.pk,
                )
                messages.error(
                    request,
                    _("Failed to fetch label for parcel %(parcel_id)s: %(err)s")
                    % {
                        "parcel_id": shipment.parcel_id,
                        "err": str(exc),
                    },
                )
                error_count += 1

        no_id_count = queryset.filter(parcel_id__isnull=True).count()

        if success_count:
            messages.success(
                request,
                _("%(count)d label(s) re-fetched successfully.")
                % {"count": success_count},
            )
        if no_id_count:
            messages.warning(
                request,
                _("%(count)d shipment(s) skipped — no parcel ID assigned yet.")
                % {"count": no_id_count},
            )

    @action(
        description=_("Download voucher PDFs (zip)"),
        permissions=["view"],
        variant=ActionVariant.PRIMARY,
        icon="folder_zip",
    )
    def download_labels_zip(self, request, queryset):
        """Download one zip of the selected shipments' voucher PDFs.

        Saves the warehouse team N round-trips when batching pickups —
        select the day's shipments, click the action, get one zip with
        all the labels. ``BoxNowLabels.fetch_labels_zip`` builds it and
        leaves out a shipment that has no parcel yet.
        """
        archive, failures = BoxNowLabels.fetch_labels_zip(queryset)

        if not archive and not failures:
            messages.warning(
                request,
                _(
                    "Selection contains no shipments with a parcel_id — "
                    "nothing to bundle."
                ),
            )
            return None
        if not archive:
            messages.error(
                request,
                _("All %(err)d shipment(s) failed — see server logs.")
                % {"err": len(failures)},
            )
            return None
        if failures:
            messages.warning(
                request,
                _(
                    "%(err)d shipment(s) failed and were skipped — "
                    "see server logs."
                )
                % {"err": len(failures)},
            )

        response = HttpResponse(archive, content_type="application/zip")
        response["Content-Disposition"] = (
            'attachment; filename="boxnow-vouchers.zip"'
        )
        return response

    # ── Detail actions ──────────────────────────────────────────────

    @action(
        description=_("Download BoxNow voucher (PDF)"),
        permissions=["view"],
        variant=ActionVariant.PRIMARY,
        icon="download",
    )
    def download_voucher_action(self, request, object_id):
        """Stream the BoxNow voucher PDF for a single shipment.

        Calls ``BoxNowLabels.fetch_label_bytes`` (which hits BoxNow's
        ``/api/v1/parcels/{id}/label.pdf`` and caches for an hour) and
        returns the bytes inline so the operator can preview-then-print
        from any modern browser. The ``attachment`` Content-Disposition
        keeps the filename predictable (``boxnow-voucher-<parcel>.pdf``)
        for filing.

        Falls back to a redirect with a flash message when the shipment
        has no parcel_id yet (e.g. ``parcel_state=pending_creation``)
        rather than 404'ing — admins are usually triaging stuck rows.
        """
        try:
            shipment = BoxNowShipment.objects.get(pk=object_id)
        except BoxNowShipment.DoesNotExist:
            messages.error(request, _("Shipment not found."))
            return redirect(
                reverse(
                    "admin:shipping_boxnow_boxnowshipment_change",
                    args=[object_id],
                )
            )

        if not shipment.parcel_id:
            messages.warning(
                request,
                _(
                    "No voucher available — shipment is in state "
                    "'%(state)s'. The BoxNow delivery-request task has "
                    "not yet assigned a parcel ID for this order."
                )
                % {"state": shipment.get_parcel_state_display()},
            )
            return redirect(
                reverse(
                    "admin:shipping_boxnow_boxnowshipment_change",
                    args=[object_id],
                )
            )

        try:
            pdf_bytes = BoxNowLabels.fetch_label_bytes(shipment)
        except Exception as exc:
            logger.exception(
                "Admin download_voucher_action failed for shipment %s",
                shipment.pk,
            )
            messages.error(
                request,
                _("Failed to fetch voucher for parcel %(parcel_id)s: %(err)s")
                % {"parcel_id": shipment.parcel_id, "err": str(exc)},
            )
            return redirect(
                reverse(
                    "admin:shipping_boxnow_boxnowshipment_change",
                    args=[object_id],
                )
            )

        filename = BoxNowLabels.label_filename(shipment)
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = str(len(pdf_bytes))
        return response

    @action(
        description=_("Create BoxNow parcel now"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="local_shipping",
        dialog=ActionDialog(
            title=_("Create the BOX NOW parcel"),
            description=_(
                "Creates a BOX NOW parcel for this shipment now. A cancelled "
                "parcel is reset and a new one is created."
            ),
        ),
    )
    def create_parcel_action(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Re-dispatch parcel creation after its data was corrected, or
        issue a new parcel for a cancelled one.

        The BoxNow counterpart of ACS's "Issue ACS voucher now". A
        permanent BoxNow rejection (bad locker, bad phone) leaves the row
        in ``pending_creation`` and nothing retries it, so the alert's
        "fix the data, then re-dispatch" needs a button to press.
        """
        change_url = reverse(
            "admin:shipping_boxnow_boxnowshipment_change", args=[object_id]
        )
        try:
            shipment = BoxNowShipment.objects.select_related("order").get(
                pk=object_id
            )
        except BoxNowShipment.DoesNotExist:
            messages.error(request, _("Shipment not found."))
            return hx_redirect(change_url)

        # A parcel BoxNow may still hold (created after a cancel, or beside
        # the saved one) is settled by the explicit release, after staff
        # have checked: a new parcel is not a statement about those.
        if BoxNowMintClaims.holds_an_unresolved_parcel(shipment.metadata or {}):
            messages.error(
                request,
                _(
                    "BOX NOW may still hold a parcel for this order that was "
                    "created after its cancel or beside another. Check with "
                    'BOX NOW, then use "Release the order\'s delivery lock" '
                    "first."
                ),
            )
            return hx_redirect(change_url)

        reissue = shipment.parcel_state == BoxNowParcelState.CANCELED
        if shipment.has_parcel and not reissue:
            messages.warning(
                request,
                _("This shipment already has a BoxNow parcel."),
            )
            return hx_redirect(change_url)

        # The service refuses an unpaid online order
        # (``ShipmentAwaitingPaymentError``), but inside a Celery task
        # whose refusal never reaches this page — so say it here.
        if shipment.order.awaits_online_payment:
            messages.error(
                request,
                _(
                    "Order #%(order)s has not been paid yet — the parcel is "
                    "created automatically once the online payment is "
                    "confirmed."
                )
                % {"order": shipment.order_id},
            )
            return hx_redirect(change_url)

        # The service refuses these too (it finishes a canceled order's
        # cancel, and refuses one whose payment all went back), inside the
        # task: a first parcel as much as a reissue.
        if shipment.order.ships_nothing:
            messages.error(
                request,
                _(
                    "Order #%(order)s is canceled or its payment was refunded "
                    "in full — a parcel would ship an order nobody pays for."
                )
                % {"order": shipment.order_id},
            )
            return hx_redirect(change_url)

        # A CANCELED parcel keeps its delivery request, which makes the
        # creation task return the dead parcel. Reset it first so a new
        # one is created.
        if reissue:
            try:
                BoxNowCancellation.reset_shipment_for_reissue(shipment)
            except Exception as exc:
                messages.error(
                    request,
                    _("Cannot reset the parcel for reissue: %(err)s")
                    % {"err": str(exc)},
                )
                return hx_redirect(change_url)
            messages.info(
                request,
                _("Cancelled parcel reset — creating a new one."),
            )

        # Pressing this says BOX NOW holds no parcel for the order (the
        # alerts that handed it to staff say to check first), so the
        # delivery lock they left is released.
        BoxNowMintClaims.clear_staff_check(shipment.pk)
        tenant_celery.dispatch_on_commit(
            boxnow_tasks.create_boxnow_shipment_for_order, [shipment.order_id]
        )
        messages.info(request, _("Parcel creation task dispatched."))
        return hx_redirect(change_url)

    @action(
        description=_("Cancel parcel via BoxNow API"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
        dialog=ActionDialog(
            title=_("Cancel the BOX NOW parcel"),
            description=_(
                "Cancels this parcel at BOX NOW. Only a parcel that is still new "
                "can be cancelled."
            ),
        ),
    )
    def cancel_parcel_action(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Cancel a single shipment from the detail page."""
        try:
            shipment = BoxNowShipment.objects.get(pk=object_id)
        except BoxNowShipment.DoesNotExist:
            messages.error(request, _("Shipment not found."))
            return hx_redirect(
                reverse(
                    "admin:shipping_boxnow_boxnowshipment_change",
                    args=[object_id],
                )
            )

        if not BoxNowCancellation.can_cancel_shipment(shipment):
            messages.warning(
                request,
                _(
                    "Parcel %(parcel_id)s is in state '%(state)s' and cannot be "
                    "canceled via BoxNow API. Only 'new' parcels are cancelable."
                )
                % {
                    "parcel_id": shipment.parcel_id or shipment.pk,
                    "state": shipment.get_parcel_state_display(),
                },
            )
            return hx_redirect(
                reverse(
                    "admin:shipping_boxnow_boxnowshipment_change",
                    args=[object_id],
                )
            )

        try:
            BoxNowCancellation.cancel_shipment(shipment, reason="admin cancel")
            messages.success(
                request,
                _("Parcel %(parcel_id)s canceled successfully.")
                % {"parcel_id": shipment.parcel_id or shipment.pk},
            )
        except Exception as exc:
            logger.exception(
                "Admin cancel_parcel_action failed for shipment %s",
                shipment.pk,
            )
            messages.error(
                request,
                _("Cancel failed: %(err)s") % {"err": str(exc)},
            )

        return hx_redirect(
            reverse(
                "admin:shipping_boxnow_boxnowshipment_change",
                args=[object_id],
            )
        )

    @action(
        description=_("Release the delivery lock"),
        permissions=["change"],
        variant=ActionVariant.DEFAULT,
        icon="lock_open",
        dialog=ActionDialog(
            title=_("Release the order's delivery lock"),
            description=_(
                "Only after you have checked with BOX NOW that it holds no "
                "parcel for this order, or cancelled the one it holds. This "
                "only ends the check: the order's address and delivery "
                "method stay locked while a shipment still has a live "
                "voucher or a parcel is still being cancelled."
            ),
        ),
    )
    def release_delivery_lock_action(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """End the check staff were handed: BOX NOW may hold a parcel for the
        order that nothing here records (an uncertain creation it listed
        parcels for, a lookup it refused, a parcel created for a canceled
        shipment that could not be canceled), and the order's delivery
        stays locked until they say it is settled."""
        change_url = reverse(
            "admin:shipping_boxnow_boxnowshipment_change", args=[object_id]
        )
        try:
            shipment = BoxNowShipment.objects.get(pk=object_id)
        except BoxNowShipment.DoesNotExist:
            messages.error(request, _("Shipment not found."))
            return hx_redirect(change_url)
        released = BoxNowMintClaims.release_delivery_lock(shipment.pk)
        if released.parcels:
            messages.success(
                request,
                ngettext(
                    "%(count)d parcel marked as dealt with.",
                    "%(count)d parcels marked as dealt with.",
                    released.parcels,
                )
                % {"count": released.parcels},
            )
        if released.in_flight:
            messages.warning(
                request,
                _(
                    "A parcel created after the cancel is still being "
                    "cancelled at BOX NOW, so it was not released: try again "
                    "in a few minutes."
                ),
            )
        if not (released.staff_check or released.parcels):
            if not released.in_flight:
                messages.warning(
                    request, _("This shipment has no check to release.")
                )
        elif ShippingService.has_live_voucher(shipment.order):
            messages.warning(
                request,
                _(
                    "The order's delivery stays locked: it still has a live "
                    "voucher or parcel, or a request in flight."
                ),
            )
        else:
            messages.success(request, _("The order's delivery is unlocked."))
        return hx_redirect(change_url)


# ── BoxNowLocker admin ──────────────────────────────────────────────────────


@admin.register(BoxNowLocker)
class BoxNowLockerAdmin(BaseModelAdmin):
    list_display = (
        "external_id",
        "name",
        "postal_code",
        "address_line_1",
        "is_active",
        "last_synced_at",
    )
    list_filter = (
        "is_active",
        "type",
        "country_code",
        ("last_synced_at", RangeDateTimeFilter),
    )
    search_fields = (
        "external_id",
        "name",
        "postal_code",
        "address_line_1",
        "address_line_2",
    )
    readonly_fields = (
        "uuid",
        "last_synced_at",
        "created_at",
        "updated_at",
    )
    fieldsets = (
        (
            _("Identification"),
            {
                "fields": (
                    "uuid",
                    "external_id",
                    "type",
                    "is_active",
                ),
            },
        ),
        (
            _("Location"),
            {
                "fields": (
                    "name",
                    "title",
                    "address_line_1",
                    "address_line_2",
                    "postal_code",
                    "country_code",
                    "lat",
                    "lng",
                    "note",
                ),
            },
        ),
        (
            _("Media & Sync"),
            {
                "fields": (
                    "image_url",
                    "last_synced_at",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )
    actions_list = ["sync_from_boxnow"]

    @action(
        description=_("Sync lockers from BoxNow API"),
        permissions=["change"],
        variant=ActionVariant.INFO,
        icon="sync",
        dialog=ActionDialog(
            title=_("Sync lockers from BOX NOW"),
            description=_(
                "Fetches every active locker from BOX NOW and updates the list: "
                "new ones are added and removed ones are deactivated."
            ),
        ),
    )
    def sync_from_boxnow(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Fetch and upsert every active APM location from BoxNow's
        destination API — the whole set, never a selection."""
        try:
            result = BoxNowLockers.sync_lockers()
            messages.success(
                request,
                _(
                    "BoxNow locker sync complete: %(created)d created, "
                    "%(updated)d updated, %(deactivated)d deactivated, "
                    "%(skipped_no_country)d skipped (no country)."
                )
                % {
                    "created": result.get("created", 0),
                    "updated": result.get("updated", 0),
                    "deactivated": result.get("deactivated", 0),
                    "skipped_no_country": result.get("skipped_no_country", 0),
                },
            )
        except Exception as exc:
            logger.exception("BoxNow locker sync failed")
            messages.error(
                request,
                _("Locker sync failed: %(err)s") % {"err": str(exc)},
            )
        return hx_redirect(
            reverse(
                f"{self.admin_site.name}:shipping_boxnow_boxnowlocker_changelist"
            )
        )

    def delete_queryset(self, request: HttpRequest, queryset) -> None:
        """A bulk delete writes many lockers in one transaction, like the
        sync and the catalogue, so it takes its turn with them
        (``shipping_boxnow.locks``)."""
        with writing_lockers():
            super().delete_queryset(request, queryset)


# ── BoxNowParcelEvent admin ─────────────────────────────────────────────────


@admin.register(BoxNowParcelEvent)
class BoxNowParcelEventAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    list_display = (
        "shipment_voucher",
        "event_type",
        "parcel_state_label",
        "event_time",
        "display_name",
        "received_at",
    )
    date_hierarchy = "event_time"
    list_filter = (
        "event_type",
        "parcel_state",
        ("event_time", RangeDateTimeFilter),
    )
    search_fields = (
        "shipment__parcel_id",
        "webhook_message_id",
    )
    readonly_fields = (
        "shipment",
        "webhook_message_id",
        "event_type",
        "parcel_state",
        "event_time",
        "display_name",
        "postal_code",
        "additional_information",
        "raw_payload",
        "received_at",
        "created_at",
        "updated_at",
    )

    # All events are immutable audit records — no fieldset editing.
    fieldsets = (
        (
            _("Event"),
            {
                "fields": (
                    "shipment",
                    "webhook_message_id",
                    "event_type",
                    "parcel_state",
                    "event_time",
                    "received_at",
                ),
            },
        ),
        (
            _("Location"),
            {
                "fields": (
                    "display_name",
                    "postal_code",
                    "additional_information",
                ),
            },
        ),
        (
            _("Raw Payload"),
            {
                "fields": ("raw_payload",),
                "classes": ("collapse",),
            },
        ),
    )
    list_select_related = ["shipment"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Voucher"), ordering="shipment__parcel_id")
    def shipment_voucher(self, obj):
        parcel_id = obj.shipment.parcel_id if obj.shipment_id else "—"
        return parcel_id or "—"

    # ``parcel_state`` on the event is the raw BoxNow vocabulary string
    # (see ``BoxNowParcelEvent`` docstring) — the field has no
    # ``choices=``, so ``get_parcel_state_display()`` doesn't exist and
    # ``admin.displays.choice_label`` can't be used here. This mirrors
    # its behaviour directly: render the raw value through the shared
    # variant map, falling back to unfold's default "-" for empty rows.
    @display(description=_("Parcel State"), label=SHIPMENT_STATE_VARIANT)
    def parcel_state_label(self, obj):
        return obj.parcel_state or None
