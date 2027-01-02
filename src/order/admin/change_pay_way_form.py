"""The "Change payment method" dialog of an order's page."""

from __future__ import annotations

from typing import Any

from django import forms
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminSelectWidget

from admin.displays import format_dt
from core.forms.choices import BLANK_CHOICE_LABEL
from order.lifecycle import pay_way_change
from order.models.order import Order
from order.payments import payment_hold
from pay_way.models import PayWay


def paid_until(order: Order) -> str:
    """Until when the customer could pay *order* online, from now."""
    return format_dt(payment_hold.deadline(order))


class ChangePayWayForm(BaseDialogForm):
    """The "Change payment method" dialog: the pay ways the order can be
    changed to now (``pay_way_change.offered_pay_ways``), and what follows."""

    form_before_template = "admin/order/next_step.html"

    pay_way = forms.ChoiceField(
        label=_("New payment method"),
        widget=UnfoldAdminSelectWidget,
        error_messages={"invalid_choice": pay_way_change.NOT_OFFERED},
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        # Ids of its own, as in every dialog over the order's page.
        super().__init__(
            request, object_id, *args, auto_id="change_%s", **kwargs
        )
        self.order = get_object_or_404(
            Order.objects.select_related("pay_way", "shipping_provider"),
            pk=object_id,
        )
        self.offered = pay_way_change.offered_pay_ways(self.order)
        field = self.fields["pay_way"]
        assert isinstance(field, forms.ChoiceField)
        field.choices = [
            ("", BLANK_CHOICE_LABEL),
            *((str(each.pk), self._label(each)) for each in self.offered),
        ]

    @staticmethod
    def _label(pay_way: PayWay) -> StrOrPromise:
        if pay_way.active:
            return pay_way.display_name
        return _("%(pay_way)s (switched off at checkout)") % {
            "pay_way": pay_way.display_name
        }

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        return {"effects": self._effects()}

    def _effects(self) -> list[StrOrPromise]:
        order = self.order
        effects: list[StrOrPromise] = []
        if order.awaits_online_payment:
            effects.append(
                _(
                    "The online payment the customer may have opened is ended "
                    "first, so that they cannot pay twice. If they have paid, "
                    "or are paying now, nothing changes and you read why."
                )
            )
        if order.confirmed_at is None:
            effects.append(
                _(
                    "With a payment on delivery or a bank transfer, the order "
                    "is confirmed at once: the customer gets the email that "
                    "you received it, and your team the email of a new order. "
                    "If it goes with a courier, its voucher is asked for."
                )
            )
        else:
            effects.append(
                _("The customer is not told of the change: tell them yourself.")
            )
        if any(pay_way_change.is_online(each) for each in self.offered):
            effects.append(
                _(
                    "With an online payment, the customer pays from the "
                    "order's page until %(time)s. After that, an unpaid order "
                    "is canceled. No email tells them: tell them yourself."
                )
                % {"time": paid_until(order)}
            )
        effects.append(
            _(
                "What the order costs stays as it is: no fee of a payment "
                "method is added or taken off."
            )
        )
        return effects
