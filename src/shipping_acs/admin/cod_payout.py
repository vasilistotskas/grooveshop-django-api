"""The ACS cash-on-delivery payout admin."""

from __future__ import annotations

from django import urls
from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    RangeDateFilter,
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from shipping_acs.admin.filters import (
    ReconciledPayoutFilter,
    UnattributedPayoutFilter,
)
from shipping_acs.admin.forms import ReconcilePayoutForm
from shipping_acs.admin.shipment import back_to_changelist
from shipping_acs.exceptions import (
    AcsPayoutReconciliationError,
)
from shipping_acs.models import (
    AcsCodPayout,
)
from shipping_acs.services.cod import AcsCod
from shipping_acs.tasks import cod as cod_tasks


@admin.register(AcsCodPayout)
class AcsCodPayoutAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Read-only ledger of ACS COD payouts (Phase 4c).

    Populated by the daily ``reconcile_acs_cod_payouts`` Celery task.
    All fields are read-only — admins reconcile by linking to the
    underlying shipment / order, not by editing payout rows.
    """

    list_display = (
        "voucher_no",
        "parcel_delivery_date",
        "cod_amount_total",
        "cod_payment_date",
        "shipment",
        "customer_ref_no_1",
    )
    date_hierarchy = "cod_payment_date"
    list_filter = (
        UnattributedPayoutFilter,
        ReconciledPayoutFilter,
        ("cod_payment_date", RangeDateFilter),
        ("parcel_delivery_date", RangeDateTimeFilter),
    )
    search_fields = (
        "voucher_no",
        "customer_ref_no_1",
        "customer_ref_no_2",
        "parcel_receiver",
    )
    readonly_fields = (
        "voucher_no",
        "shipment",
        "customer_code",
        "pod",
        "parcel_sender",
        "parcel_receiver",
        "parcel_pickup_date",
        "parcel_delivery_date",
        "customer_ref_no_1",
        "customer_ref_no_2",
        "cod_amount_total",
        "cod_amount_cash",
        "cod_amount_card",
        "cod_payment_date",
        "row_fingerprint",
        "reconciled_at",
        "reconciled_by",
        "reconciliation_note",
        "raw_payload",
        "created_at",
        "updated_at",
    )
    # Shown read-only as ``reconciled_by``.
    exclude = ("reconciled_by_id",)
    # Reconciles every payout, not a row: a list action, not a row one.
    actions_list = ["run_reconciliation"]
    actions_row = ["mark_reconciled"]
    actions_detail = ["mark_reconciled"]

    @action(
        description=_("Mark as reconciled"),
        permissions=["change"],
        icon="task_alt",
        dialog=ActionDialog(
            title=_("Mark payout as reconciled"),
            description=_(
                "Use once this payout has been accounted for although no "
                "shipment of the store explains it. It stops counting as "
                "needing attention on the dashboard. The payout itself is "
                "kept unchanged."
            ),
            form_class=ReconcilePayoutForm,
        ),
    )
    def mark_reconciled(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        payout = AcsCodPayout.objects.get(pk=object_id)
        try:
            AcsCod.reconcile_cod_payout(
                payout, user=request.user, note=form.cleaned_data["note"]
            )
        except AcsPayoutReconciliationError as exc:
            # The service names the exact reason (tied to a shipment,
            # already reconciled): say it verbatim.
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(
                request, _("Payout marked as reconciled."), messages.SUCCESS
            )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:shipping_acs_acscodpayout_changelist"
                ),
            }
        )

    @action(
        description=_("Run COD reconciliation now"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        dialog=ActionDialog(
            title=_("Run COD reconciliation"),
            description=_(
                "Matches ACS's cash-on-delivery payouts with the orders now, "
                "without waiting for the scheduled run."
            ),
        ),
    )
    def run_reconciliation(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        cod_tasks.reconcile_acs_cod_payouts.delay()
        messages.info(request, _("COD reconciliation task dispatched."))
        return back_to_changelist(self)
