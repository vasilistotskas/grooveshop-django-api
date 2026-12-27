"""The order page's button for a customer who kept the goods of an order that
had closed unpaid (``order.lifecycle.kept_goods``)."""

from __future__ import annotations

import json
from typing import Any

from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django_stubs_ext import StrOrPromise
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.forms import BaseDialogForm

from admin.displays import money
from admin.responses import hx_redirect
from order.admin.order_helpers import OrderAdminHelpers
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import (
    Document,
    KeptGoodsRefused,
    KeptSale,
)
from order.models.order import Order

_DOCUMENT: dict[Document, StrOrPromise] = {
    Document.NEW: gettext_lazy(
        "The receipt that was credited or canceled stays as it is in myDATA, "
        "and the sale gets a new one, which the customer is emailed."
    ),
    Document.FIRST: gettext_lazy(
        "The receipt of the order was never credited, so it stands."
    ),
    Document.BY_THE_STORE: gettext_lazy(
        "The platform issues no document for this order: issue the sale's "
        "yourself."
    ),
}


class KeptGoodsForm(BaseDialogForm):
    """Says what putting the sale back does, by the order as it is. ``shown``
    carries that, so that the answer acts on it alone."""

    form_before_template = "admin/order/next_step.html"

    shown = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, auto_id="kept_%s", **kwargs)
        self.order = get_object_or_404(Order, pk=object_id)
        self.sale = kept_goods.describe(self.order)
        self.fields["shown"].initial = self.state_of(self.order, self.sale)

    @staticmethod
    def state_of(order: Order, sale: KeptSale) -> str:
        return json.dumps(
            [
                order.status,
                str(sale.held.amount),
                str(sale.gift_card_returned.amount),
                sale.points_returned,
                sale.units_back,
                sale.document.value,
            ]
        )

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        if (why := kept_goods.refusal(self.order)) is not None:
            return {"warnings": [why]}
        return {"warnings": self._short_of(), "effects": self._effects()}

    def _short_of(self) -> list[str]:
        """What the customer has besides the goods."""
        short = []
        if self.sale.gift_card_returned:
            short.append(
                _(
                    "%(amount)s went back onto the customer's gift card, and "
                    "stays there: the receipt is for the rest."
                )
                % {"amount": money(self.sale.gift_card_returned.amount)}
            )
        if points := self.sale.points_returned:
            short.append(
                ngettext(
                    "%(count)d point went back to the customer, and stays "
                    "with them.",
                    "%(count)d points went back to the customer, and stay "
                    "with them.",
                    points,
                )
                % {"count": points}
            )
        return short

    def _effects(self) -> list[StrOrPromise]:
        effects: list[StrOrPromise] = [
            _("You hold %(amount)s that the courier collected for this order.")
            % {"amount": money(self.sale.held.amount)},
            _DOCUMENT[self.sale.document],
            _(
                "The order counts as delivered and paid from now on, and its "
                "sale counts in this month's turnover."
            ),
        ]
        if units := self.sale.units_back:
            effects.append(
                ngettext(
                    "%(count)d unit that went back into stock is taken off it "
                    "again.",
                    "%(count)d units that went back into stock are taken off "
                    "it again.",
                    units,
                )
                % {"count": units}
            )
        return effects


class OrderKeptGoodsMixin(OrderAdminHelpers):
    @action(
        description=gettext_lazy("The customer kept the goods"),
        icon="inventory",
        permissions=["change", "put_sale_back"],
        dialog=ActionDialog(
            title=gettext_lazy("Did the customer keep the goods?"),
            description=gettext_lazy(
                "The order closed unpaid, and the money came after it. If the "
                "goods came back to you, close this window and refund the "
                "money instead."
            ),
            form_class=KeptGoodsForm,
            form_submit_text=gettext_lazy("Yes, put the sale back"),
        ),
    )
    def put_sale_back(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=object_id)
                if form.cleaned_data["shown"] != form.state_of(
                    order, kept_goods.describe(order)
                ):
                    raise KeptGoodsRefused(
                        _(
                            "Nothing was changed: the order is not as it was "
                            "when you opened the window. Open it again."
                        )
                    )
                kept_goods.customer_kept_the_goods(order, user=request.user)
                self.log_change(
                    request,
                    order,
                    "The customer kept the goods: sale put back",
                )
        except KeptGoodsRefused as refused:
            self.message_user(request, str(refused), messages.ERROR)
        else:
            self.message_user(
                request,
                _("The sale of order %(order_id)s is put back.")
                % {"order_id": order.pk},
                messages.SUCCESS,
            )
        return hx_redirect(self._order_change_url(object_id))

    def has_put_sale_back_permission(self, request, object_id=None):
        """Offered only where the money says so (``kept_goods.is_offered``)."""
        order = (
            Order.objects.filter(pk=object_id).first()
            if object_id is not None
            else None
        )
        return order is not None and kept_goods.is_offered(order)
