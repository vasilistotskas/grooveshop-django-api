"""The dialog of an act on the order's receipt."""

from __future__ import annotations

from typing import Any

from django import forms
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from unfold.forms import BaseDialogForm

from order.models.invoice import Invoice
from order.models.order import Order


class ShownReceiptForm(BaseDialogForm):
    """Names the receipt in force, and carries which one it named: the answer
    is about that one alone. Another may have taken its place since
    (``order.tasks.receipts.issue_receipt_for_staff``), and then the act says
    so and does nothing (``credit_receipts.another_receipt``). Empty when the
    order had none."""

    form_before_template = "admin/order/next_step.html"

    receipt = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(
            request, object_id, *args, auto_id="receipt_%s", **kwargs
        )
        self.shown = Invoice.objects.of(get_object_or_404(Order, pk=object_id))
        if self.shown is not None:
            self.fields["receipt"].initial = self.shown.pk

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        if self.shown is None:
            return {}
        return {
            "effects": [
                _("Receipt %(receipt)s, %(total)s.")
                % {
                    "receipt": self.shown.invoice_number,
                    "total": self.shown.total,
                }
            ]
        }
