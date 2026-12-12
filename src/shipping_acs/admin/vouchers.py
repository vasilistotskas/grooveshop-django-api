"""The admins of the vouchers ACS named but the store never minted, and of the held voucher requests."""

from __future__ import annotations

from django import urls
from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from shipping_acs import voucher_hold
from shipping_acs.admin.filters import (
    UnrecognisedVoucherResolvedFilter,
    VoucherHoldInForceFilter,
)
from shipping_acs.admin.forms import ResolveUnrecognisedVoucherForm
from shipping_acs.admin.shipment import local_time
from shipping_acs.attention import (
    voucher_requests_held,
)
from shipping_acs.exceptions import (
    AcsError,
)
from shipping_acs.models import (
    AcsUnrecognisedVoucher,
    AcsVoucherHold,
)
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from shipping_acs.tasks import vouchers as voucher_tasks
from tenant import celery as tenant_celery


@admin.register(AcsUnrecognisedVoucher)
class AcsUnrecognisedVoucherAdmin(BaseModelAdmin):
    """Vouchers ACS named on a refused pickup list that match no shipment.

    Readable by the store staff who work the ACS shipments: the rows hold
    voucher numbers and staff notes. A voucher is adopted from the
    shipment it belongs to ("Adopt ACS voucher"), deleted at ACS while it
    is on no pickup list, or marked as checked.
    """

    staff_actor_fields = ("resolved_by",)
    list_display = (
        "voucher_no",
        "source",
        "pickup_date",
        "first_seen_at",
        "last_seen_at",
        "resolution",
        "resolved_at",
    )
    list_filter = (UnrecognisedVoucherResolvedFilter, "source", "resolution")
    search_fields = ("voucher_no",)
    readonly_fields = (
        "voucher_no",
        "source",
        "duplicate_of",
        "pickup_date",
        "first_seen_at",
        "last_seen_at",
        "resolution",
        "resolved_at",
        "resolved_by",
        "resolution_note",
        "shipment",
        "created_at",
        "updated_at",
    )
    exclude = ("resolved_by_id",)
    actions_detail = ["delete_at_acs", "mark_checked"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_delete_at_acs_permission(self, request, object_id=None) -> bool:
        """Deleting at ACS cannot be undone, so it asks what a deletion
        asks: the role's ``delete`` on these rows, besides ``change`` for
        resolving the row here. Read from the backend, not through
        ``has_delete_permission``, which refuses everyone because a row
        is resolved, never removed."""
        return self.has_change_permission(request) and request.user.has_perm(
            "shipping_acs.delete_acsunrecognisedvoucher"
        )

    @staticmethod
    def _back_to_voucher(object_id) -> HttpResponse:
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:shipping_acs_acsunrecognisedvoucher_change",
                    args=[object_id],
                ),
            }
        )

    @action(
        description=_("Delete at ACS"),
        permissions=["delete_at_acs"],
        icon="delete",
        variant=ActionVariant.DANGER,
        dialog=ActionDialog(
            title=_("Delete this voucher at ACS"),
            description=_(
                "Deletes the voucher at ACS. ACS allows it only while the "
                "voucher is on no pickup list. It is refused while an order "
                "waits for a voucher whose request had an unknown outcome, "
                "because this may be that order's voucher."
            ),
            form_class=ResolveUnrecognisedVoucherForm,
        ),
    )
    def delete_at_acs(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        row = AcsUnrecognisedVoucher.objects.get(pk=object_id)
        try:
            AcsUnrecognisedVouchers.delete_unrecognised_voucher(
                row, user=request.user, note=form.cleaned_data["note"]
            )
        except AcsError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(
                request,
                _("Voucher %(voucher)s was deleted at ACS.")
                % {"voucher": row.voucher_no},
                messages.SUCCESS,
            )
        return self._back_to_voucher(object_id)

    @action(
        description=_("Mark as checked"),
        permissions=["change"],
        icon="task_alt",
        dialog=ActionDialog(
            title=_("Mark this voucher as checked"),
            description=_(
                "Use it when you know the voucher (made in the ACS portal, "
                "handled at an ACS store). It stops being counted; nothing "
                "is sent to ACS."
            ),
            form_class=ResolveUnrecognisedVoucherForm,
        ),
    )
    def mark_checked(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        row = AcsUnrecognisedVoucher.objects.get(pk=object_id)
        try:
            AcsUnrecognisedVouchers.mark_unrecognised_voucher_checked(
                row, user=request.user, note=form.cleaned_data["note"]
            )
        except AcsError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(
                request,
                _("Voucher %(voucher)s marked as checked.")
                % {"voucher": row.voucher_no},
                messages.SUCCESS,
            )
        return self._back_to_voucher(object_id)


@admin.register(AcsVoucherHold)
class AcsVoucherHoldAdmin(BaseModelAdmin):
    """The spans in which the store's voucher requests waited for ACS.

    A record, never edited: a hold begins with a voucher request whose
    answer was lost and ends when ACS answers one again
    (:mod:`shipping_acs.voucher_hold`). The one thing staff do here is
    say that ACS answers again, which sends one request at once instead
    of after the wait.
    """

    list_display = (
        "started_at",
        "ended_at",
        "state",
        "failed_trials",
        "last_failure_at",
        "reason",
    )
    list_filter = (VoucherHoldInForceFilter,)
    readonly_fields = (
        "started_at",
        "ended_at",
        "state",
        "reason",
        "last_failure_at",
        "failed_trials",
        "asked_again_after",
        "trial_allowed_at",
        "trial_until",
    )
    fields = readonly_fields
    actions_detail = ["allow_one_request"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description=_("State"))
    def state(self, obj: AcsVoucherHold) -> str:
        if obj.ended_at is not None:
            return str(_("Ended: ACS answered"))
        if obj.trial_allowed_at is None:
            return str(_("Held: nothing is sent"))
        if voucher_requests_held().exists():
            return str(_("One request first"))
        return str(_("No request waits: the next one goes alone"))

    @admin.display(description=_("ACS is asked again after"))
    def asked_again_after(self, obj: AcsVoucherHold) -> str:
        if obj.ended_at is not None or obj.trial_allowed_at is not None:
            return "-"
        return local_time(obj.retry_after)

    @action(
        description=_("ACS answers again: send one request"),
        icon="play_arrow",
        variant=ActionVariant.PRIMARY,
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Send one voucher request to ACS now"),
            description=_(
                "Use it when you know ACS answers again and do not want to "
                "wait. One held voucher request is sent first; the others "
                "follow only after ACS answers it. If that answer is lost "
                "too, that one order has to be checked at the ACS portal "
                "and the rest keep waiting."
            ),
        ),
    )
    def allow_one_request(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        hold = voucher_hold.in_force()
        if hold is None or str(hold.pk) != str(object_id):
            self.message_user(
                request,
                _("This hold is no longer in force."),
                messages.WARNING,
            )
        elif not voucher_hold.allow_trial():
            # Nothing changed, so nothing is logged or dispatched: one
            # request was already allowed (it is out, or goes on the
            # next tick), or the hold ended a moment ago.
            self.message_user(
                request,
                _("This hold is no longer in force.")
                if voucher_hold.in_force() is None
                else _(
                    "One voucher request was already allowed to go first. "
                    "Nothing more was sent."
                ),
                messages.WARNING,
            )
        else:
            self.log_change(
                request,
                hold,
                "Said ACS answers again: one voucher request sent first",
            )
            tenant_celery.dispatch_on_commit(
                voucher_tasks.issue_held_acs_vouchers
            )
            self.message_user(
                request,
                _(
                    "One held voucher request is being sent to ACS. The "
                    "others follow once ACS answers it."
                ),
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:shipping_acs_acsvoucherhold_change",
                    args=[object_id],
                ),
            }
        )
