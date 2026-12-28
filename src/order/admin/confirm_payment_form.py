"""The "Confirm payment received" dialog of an order's page."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django import forms
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminTextInputWidget

from core.forms.numbers import TypedDecimalField
from order.couriers import linked_couriers, parcel_number
from order.enum.status import OrderStatus
from order.lifecycle import next_steps
from order.models.order import Order
from order.payments.offline_settlement import OfflineSettlementService
from shipping.followed_parcel import cash_to_come


class ConfirmPaymentForm(BaseDialogForm):
    """The "Confirm payment received" dialog. It asks what the order's kind
    of payment needs: the bank's reference of a transfer, or the courier
    company and its payout's reference for cash it collected on delivery."""

    form_before_template = "admin/order/next_step.html"

    amount = TypedDecimalField(
        label=_("Amount received"),
        max_digits=11,
        decimal_places=2,
        min_value=Decimal("0.01"),
        help_text=_("Exactly what the order costs."),
    )
    courier = forms.CharField(
        label=_("Courier company"),
        max_length=100,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "Who collected the cash. For your own driver, write their name."
        ),
    )
    reference = forms.CharField(
        label=_("Bank transaction reference"),
        max_length=100,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "The bank's id for the transfer. One transfer cannot pay two "
            "orders."
        ),
    )
    note = forms.CharField(
        label=_("Note"),
        max_length=150,
        required=False,
        widget=UnfoldAdminTextInputWidget,
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        # Ids of its own, as in every dialog over the order's page.
        super().__init__(
            request, object_id, *args, auto_id="confirm_%s", **kwargs
        )
        self.order = get_object_or_404(
            Order.objects.select_related("pay_way"), pk=object_id
        )
        self.on_delivery = next_steps.cash_to_confirm(self.order)
        #: The company of the parcel the order follows, as the field offers it.
        self.company = ""
        self.fields["amount"].initial = self.order.amount_due.amount
        if self.on_delivery:
            self._ask_about_the_payout()
        else:
            del self.fields["courier"]

    def _ask_about_the_payout(self) -> None:
        if parcel_number(self.order):
            recorded = self.order.shipping_carrier
            self.company = str(dict(linked_couriers()).get(recorded, recorded))
            self.fields["courier"].initial = self.company
        reference = self.fields["reference"]
        reference.label = _("Payout reference")
        reference.help_text = _(
            "The number on the company's payout. One payout can cover many "
            "orders: write the same on each. For your own driver, write the "
            "date or your receipt's number."
        )

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        if not self.on_delivery:
            return {
                "effects": [
                    _(
                        "Records the transfer on the order's payment ledger "
                        "and marks the order paid. Who confirmed it, when and "
                        "how much is kept on the order."
                    )
                ]
            }
        names = dict(linked_couriers())
        return {
            "warnings": [
                _(
                    "%(carrier)s also has parcel %(number)s of this order, "
                    "paid on delivery. If it reports cash too, the order "
                    "shows as paid twice, and you refund one of the two."
                )
                % {
                    "carrier": names.get(live.carrier, live.carrier),
                    "number": live.voucher.number,
                }
                for live in cash_to_come(self.order).of_replaced_parcels
            ]
            + self._cash_of_the_same_parcel(),
            "effects": self._effects_of_the_cash(),
        }

    def _cash_of_the_same_parcel(self) -> list[StrOrPromise]:
        others = OfflineSettlementService.orders_with_cash_of_its_parcel(
            self.order, courier=self.company
        )
        if not others:
            return []
        return [
            _(
                "Cash of %(courier)s's parcel %(number)s is already recorded "
                "on order %(others)s. If the orders went in one parcel, go on. "
                "If not, one of the tracking numbers is wrong: check that this "
                "order's cash came too."
            )
            % {
                "courier": self.company,
                "number": self.order.tracking_number,
                "others": ", ".join(str(pk) for pk in others),
            }
        ]

    def _effects_of_the_cash(self) -> list[StrOrPromise]:
        if self.order.status == OrderStatus.COMPLETED:
            return [
                _(
                    "Records the cash on the order's payment ledger and marks "
                    "the order paid. Who confirmed it, when and how much is "
                    "kept on the order. The customer gets no message about "
                    "the payment."
                )
            ]
        return [
            _(
                "Records the cash on the order's payment ledger, marks the "
                "order paid and completes it. Who confirmed it, when and how "
                "much is kept on the order. The customer gets no message "
                "about the payment."
            ),
            *next_steps.points_given(self.order),
        ]
