"""The dialog forms of the ACS admin actions."""

from __future__ import annotations

from django import forms
from django.utils.translation import gettext_lazy as _
from unfold.forms import BaseDialogForm
from unfold.widgets import (
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
)

from shipping.admin_forms import VoucherRequestForm
from shipping_acs.models import AcsShipment


class CodReceivedOutsideAcsForm(BaseDialogForm):
    note = forms.CharField(
        label=_("Note"),
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text=_(
            "How the money arrived (bank transfer reference, hand "
            "delivery, ...). Recorded on the shipment's audit trail."
        ),
    )


class CancelVoucherForm(BaseDialogForm):
    reason = forms.CharField(
        label=_("Reason"),
        required=False,
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text=_(
            "Why the voucher is cancelled (for example a corrected "
            "address). Kept on the shipment."
        ),
    )


class AdoptVoucherForm(BaseDialogForm):
    voucher_no = forms.CharField(
        label=_("Voucher number"),
        max_length=20,
        widget=UnfoldAdminTextInputWidget(),
        help_text=_("The voucher number as the ACS portal shows it."),
    )
    confirmed_by_hand = forms.CharField(
        label=_("Confirmed by hand"),
        required=False,
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text=_(
            "Only when ACS spells the recipient differently from the voucher "
            "request: how you confirmed in the ACS portal that this is the "
            "order's parcel. Kept on the order."
        ),
    )


class IssueVoucherForm(VoucherRequestForm):
    shipment_model = AcsShipment


class CloseVoucherRequestForm(BaseDialogForm):
    note = forms.CharField(
        label=_("How you checked"),
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text=_(
            "Where you looked for a voucher of this order at ACS. Kept on "
            "the order."
        ),
    )


class RequestVoucherAgainForm(CloseVoucherRequestForm, IssueVoucherForm):
    """The same check, before another voucher is requested."""


class ResolveUnrecognisedVoucherForm(BaseDialogForm):
    note = forms.CharField(
        label=_("Note"),
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text=_(
            "What the voucher is (made in the ACS portal, handled at an "
            "ACS store, ...). Kept on the voucher."
        ),
    )


class ReconcilePayoutForm(BaseDialogForm):
    note = forms.CharField(
        label=_("Note"),
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text=_(
            "How the payout was accounted for (the off-system sale, the "
            "invoice, the line of the ACS report). Kept on the payout."
        ),
    )
