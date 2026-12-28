"""The dialogs of an order's next step: what the step sets off, and, for
"Ship", the courier and the tracking number."""

from __future__ import annotations

import json
from typing import Any, ClassVar

from django import forms, urls
from django.contrib.admin.templatetags.admin_urls import admin_urlname
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404
from django.utils.safestring import SafeString
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextInputWidget

from core.forms.choices import BLANK_CHOICE_LABEL
from order.admin.bulk_question import as_shown
from order.couriers import linked_couriers
from order.edit_rules import tracking_refusal, voucher_keeping_its_number
from order.enum.status import OrderStatus
from order.lifecycle.next_steps import (
    cash_note,
    dispute_note,
    payment_note,
    payment_received,
    staff_steps,
    step_effects,
)
from order.models.order import Order
from order.tasks.shipping_email import (
    has_tracking_to_send,
)
from shipping.services import ShippingService
from shipping.voucher_requests import drops_a_request

#: The choice for a courier the storefront has no tracking page of.
ANOTHER_COURIER = "another"


class NextStepForm(BaseDialogForm):
    """The question before an order moves to :attr:`step`.

    ``shown`` carries the order as the dialog showed it, so the answer acts
    on that order only: one that moved since, by a second tap or a second
    person, is left as it is (``OrderNextStepMixin``)."""

    step: ClassVar[OrderStatus]
    form_before_template = "admin/order/next_step.html"

    shown = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, request, object_id=None, *args, **kwargs):
        # Ids of its own: the order's page behind the dialog has a field of
        # the same name, and a label would lead to that one.
        super().__init__(request, object_id, *args, auto_id="step_%s", **kwargs)
        self.order = get_object_or_404(
            Order.objects.select_related("pay_way"), pk=object_id
        )
        self.offered = self.step in staff_steps(self.order)
        self.fields["shown"].initial = self.state_of(self.order)

    @staticmethod
    def state_of(order: Order) -> str:
        """What the dialog says of *order*, to tell it apart later. A dispute
        moves neither its status nor its payment's, and the dialog warns of
        it."""
        return json.dumps([as_shown(order), bool(dispute_note(order))])

    def effects(self) -> list[StrOrPromise]:
        return step_effects(self.order, self.step, tracked=False)

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        order = self.order
        return {
            "order": order,
            "warnings": [
                *([] if payment_received(order) else [payment_note(order)]),
                *dispute_note(order),
            ],
            "effects": self.effects(),
        }


class StartProcessingForm(NextStepForm):
    step = OrderStatus.PROCESSING

    def effects(self) -> list[StrOrPromise]:
        return [_("The customer is not told of this step.")]


class DeliveredForm(NextStepForm):
    step = OrderStatus.DELIVERED


class CompletedForm(NextStepForm):
    step = OrderStatus.COMPLETED

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        context = super().get_before_template_context(request, object_id)
        return {
            **context,
            "warnings": [*context["warnings"], *cash_note(self.order)],
        }


class ShipOrderForm(NextStepForm):
    """ "Ship". While a voucher keeps other numbers off the order
    (``order.edit_rules.voucher_keeping_its_number``) the dialog shows it and
    asks for none. A voucher that cannot be canceled any more is offered: its
    number stands unless another parcel's is written over it."""

    step = OrderStatus.SHIPPED

    courier = forms.ChoiceField(
        label=_("Courier"),
        required=False,
        widget=UnfoldAdminSelectWidget,
    )
    courier_name = forms.CharField(
        label=_("The courier's name"),
        max_length=255,
        required=False,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "The customer sees the name and the number, without a link to "
            "the parcel's page."
        ),
    )
    tracking_number = forms.CharField(
        label=_("Tracking Number"),
        max_length=255,
        required=False,
        widget=UnfoldAdminTextInputWidget(
            attrs={"autocomplete": "off", "autocapitalize": "characters"}
        ),
        help_text=_(
            "Leave both empty if you deliver the order yourself. The "
            "shipping email does not leave without them."
        ),
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        self.keeping = voucher_keeping_its_number(self.order)
        self.live = self.keeping or next(
            iter(ShippingService.live_vouchers(self.order)), None
        )
        if self.keeping is not None or not self.offered:
            for name in ("courier", "courier_name", "tracking_number"):
                del self.fields[name]
        else:
            self._offer_couriers()

    def _offer_couriers(self) -> None:
        couriers = linked_couriers()
        courier = self.fields["courier"]
        assert isinstance(courier, forms.ChoiceField)
        courier.choices = [
            ("", BLANK_CHOICE_LABEL),
            *couriers,
            (ANOTHER_COURIER, _("Another courier")),
        ]
        if self.live is not None:
            # Its courier has a parcel of the order, so one number is due.
            self.fields["tracking_number"].help_text = ""
        number, recorded = (
            self.order.tracking_number,
            self.order.shipping_carrier,
        )
        if not number or self._holds_a_canceled_number():
            if self.live is not None:
                number, recorded = self.live.voucher.number, self.live.carrier
            elif number:
                return
        known = {name.lower(): name for name, _label in couriers}
        if recorded.lower() in known:
            courier.initial = known[recorded.lower()]
        elif recorded:
            courier.initial = ANOTHER_COURIER
            self.fields["courier_name"].initial = recorded
        self.fields["tracking_number"].initial = number

    def _holds_a_canceled_number(self) -> bool:
        return ShippingService.is_canceled_number(
            self.order, self.order.tracking_number, self.order.shipping_carrier
        )

    @staticmethod
    def state_of(order: Order) -> str:
        return json.dumps(
            [
                NextStepForm.state_of(order),
                [
                    [
                        live.carrier,
                        live.voucher.state.value,
                        live.voucher.number,
                    ]
                    for live in ShippingService.live_vouchers(order)
                ],
                voucher_keeping_its_number(order) is not None,
                drops_a_request(order),
                order.shipping_carrier,
                order.tracking_number,
            ]
        )

    def effects(self) -> list[StrOrPromise]:
        return step_effects(
            self.order,
            self.step,
            # Asked for here, and may be left empty.
            tracked=None
            if self.keeping is None
            else bool(self.keeping.voucher.number)
            or has_tracking_to_send(self.order),
        )

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        order = self.order
        names = dict(linked_couriers())
        context = {
            **super().get_before_template_context(request, object_id),
            "carrier": names.get(
                order.shipping_carrier, order.shipping_carrier
            ),
            # With a voucher asked for again there is no number to write.
            "canceled_number": order.tracking_number
            if self.live is None and self._holds_a_canceled_number()
            else None,
        }
        if self.live is not None:
            context |= {
                "voucher": self.live.voucher,
                "voucher_state": self.live.voucher.state.value,
                "voucher_replaceable": self.keeping is None,
                "voucher_carrier": names.get(
                    self.live.carrier, self.live.carrier
                ),
                "shipment_url": urls.reverse(
                    admin_urlname(
                        self.live.shipment._meta, SafeString("change")
                    ),
                    args=[self.live.shipment.pk],
                ),
                "typed_number": has_tracking_to_send(order),
            }
        return context

    def clean(self):
        cleaned = super().clean()
        # An answer about the order as it was (a voucher put on a pickup list
        # since) is not judged by what is asked now: it changes nothing, and
        # says so (``OrderNextStepMixin._move_on``).
        if "courier" not in self.fields or self.cleaned_data.get(
            "shown"
        ) != self.state_of(self.order):
            return cleaned
        courier = self.cleaned_data.get("courier", "")
        if courier == ANOTHER_COURIER:
            courier = self.cleaned_data.get("courier_name", "")
            if not courier and not self.has_error("courier_name"):
                self.add_error(
                    "courier_name",
                    ValidationError(
                        _("Write the courier's name."), code="required"
                    ),
                )
                return cleaned
        number = self.cleaned_data.get("tracking_number", "")
        if refusal := tracking_refusal(self.order, number, courier):
            self.add_error(
                "tracking_number",
                ValidationError(refusal.message, code=refusal.code),
            )
        if self.errors or bool(courier) == bool(number):
            return cleaned
        if number:
            self.add_error(
                "courier",
                ValidationError(
                    _("Choose the courier of this tracking number."),
                    code="required",
                ),
            )
        else:
            self.add_error(
                "tracking_number",
                ValidationError(
                    _(
                        "Write the courier's tracking number, or choose no "
                        "courier."
                    ),
                    code="required",
                ),
            )
        return cleaned

    def tracking(self) -> tuple[str, str] | None:
        """The number and the courier to put on the order (both empty for
        none), or ``None`` to leave it as it is: its carrier still has to give
        them. A voucher that can be canceled gives the shipment's own, as the
        dialog said."""
        if self.keeping is not None:
            number = self.keeping.voucher.number
            return (number, self.keeping.carrier) if number else None
        courier = self.cleaned_data["courier"]
        if courier == ANOTHER_COURIER:
            courier = self.cleaned_data["courier_name"]
        return self.cleaned_data["tracking_number"], courier
