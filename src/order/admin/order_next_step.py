"""The order page's buttons for the order's next step: start processing,
ship, delivered, completed.

Which are shown is ``order.lifecycle.next_steps.staff_steps``. What an
answered dialog does is decided again under the order's row lock, and only
for the order as the dialog showed it: a second tap, a second person or a
page left open says so and changes nothing. That is a message and not a
refused permission, because the dialog's request would show nothing of a
403."""

from __future__ import annotations

import functools
from collections.abc import Callable

from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from unfold.dataclasses import ActionDialog, UnfoldAction
from unfold.decorators import action
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm

from admin.responses import hx_redirect
from order.admin.next_step_forms import (
    CompletedForm,
    DeliveredForm,
    NextStepForm,
    ShipOrderForm,
    StartProcessingForm,
)
from order.admin.order_helpers import OrderAdminHelpers
from order.enum.status import OrderStatus
from order.lifecycle.next_steps import (
    cash_to_confirm,
    staff_steps,
    why_not_sent,
)
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.tracking import add_tracking_info, advance_to_shipped
from order.models.order import Order
from shipping.locks import lock_order_and_shipments

#: The button of each step.
STEP_ACTIONS: dict[OrderStatus, str] = {
    OrderStatus.PROCESSING: "start_processing",
    OrderStatus.SHIPPED: "ship_order",
    OrderStatus.DELIVERED: "record_delivered",
    OrderStatus.COMPLETED: "complete_order",
}

#: The button that records cash on delivery on staff's word
#: (``OrderPaymentActionsMixin.confirm_offline_payment``).
CONFIRM_PAYMENT_ACTION = "confirm_offline_payment"


def step_action(step: OrderStatus):
    """Over ``@action``: an order that does not take *step* gets why, with no
    button to press, in place of the dialog."""

    def decorate(view: Callable[..., HttpResponse]):
        @functools.wraps(view)
        def opened(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
            if request.method != "GET" or not self.has_change_permission(
                request
            ):
                return view(self, request, *args, **kwargs)
            order = get_object_or_404(
                Order.objects.select_related("pay_way"), pk=kwargs["object_id"]
            )
            if step in staff_steps(order):
                return view(self, request, *args, **kwargs)
            return render(
                request,
                "admin/order/step_does_not_fit.html",
                {
                    "why": why_not_sent(order)
                    or _(
                        "This does not fit the order as it is now: “%(status)s”. "
                        "Someone may have changed it while you had its page open."
                    )
                    % {"status": order.get_status_display()},
                    "order_url": self._order_change_url(order.pk),
                },
            )

        return opened

    return decorate


class OrderNextStepMixin(OrderAdminHelpers):
    """The buttons that move an order on from its own page."""

    @step_action(OrderStatus.PROCESSING)
    @action(
        description=_("Start processing"),
        icon="play_arrow",
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Start processing this order?"),
            form_class=StartProcessingForm,
            form_submit_text=_("Start processing"),
        ),
    )
    def start_processing(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        return self._move_on(
            request,
            form,
            lambda order: OrderLifecycleService.update_order_status(
                order, OrderStatus.PROCESSING
            ),
            _("Order %(order_id)s marked as processing"),
        )

    @step_action(OrderStatus.SHIPPED)
    @action(
        description=_("Ship"),
        icon="local_shipping",
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Ship this order"),
            form_class=ShipOrderForm,
            form_submit_text=_("Ship"),
        ),
    )
    def ship_order(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        def ship(order: Order) -> None:
            if tracking := form.tracking():
                add_tracking_info(order, *tracking)
            else:
                advance_to_shipped(order)

        return self._move_on(
            request, form, ship, _("Order %(order_id)s marked as shipped")
        )

    @step_action(OrderStatus.DELIVERED)
    @action(
        description=_("Delivered"),
        icon="check_circle",
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Was this order delivered?"),
            form_class=DeliveredForm,
            form_submit_text=_("Yes, it was delivered"),
        ),
    )
    def record_delivered(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        return self._move_on(
            request,
            form,
            lambda order: OrderLifecycleService.update_order_status(
                order, OrderStatus.DELIVERED
            ),
            _("Order %(order_id)s marked as delivered"),
        )

    @step_action(OrderStatus.COMPLETED)
    @action(
        description=_("Completed"),
        icon="task_alt",
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Is this order completed?"),
            form_class=CompletedForm,
            form_submit_text=_("Yes, it is completed"),
        ),
    )
    def complete_order(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        return self._move_on(
            request,
            form,
            lambda order: OrderLifecycleService.update_order_status(
                order, OrderStatus.COMPLETED
            ),
            _("Order %(order_id)s marked as completed"),
        )

    def _move_on(
        self,
        request: HttpRequest,
        form: NextStepForm,
        move: Callable[[Order], object],
        done: StrOrPromise,
    ) -> HttpResponse:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=form.order.pk)
            # Its shipments too, in the order every path takes them: a voucher
            # canceled now waits, and is not canceled between the comparison
            # and the write.
            lock_order_and_shipments(order.pk)
            as_asked = form.cleaned_data["shown"] == form.state_of(order)
            moves = as_asked and form.step in staff_steps(order)
            if moves:
                move(order)
                self.log_change(
                    request, order, [{"changed": {"fields": ["Status"]}}]
                )
        if moves:
            self.message_user(
                request, done % {"order_id": order.pk}, messages.SUCCESS
            )
        else:
            self.message_user(
                request,
                _(
                    "Nothing was changed: order %(order_id)s is not as it "
                    "was when you opened it. It is now “%(status)s” and its "
                    "payment “%(payment)s”."
                )
                % {
                    "order_id": order.pk,
                    "status": order.get_status_display(),
                    "payment": order.get_payment_status_display(),
                },
                messages.WARNING,
            )
        return hx_redirect(self._order_change_url(order.pk))

    def _fitting_steps(
        self, order: Order, actions: list[UnfoldAction]
    ) -> list[UnfoldAction]:
        """*actions* without the steps *order* does not take now; the next
        one is the page's primary button. Cash on delivery that only staff can
        record comes before them all."""
        prefix = f"{self.model._meta.app_label}_{self.model._meta.model_name}_"
        steps = [prefix + STEP_ACTIONS[step] for step in staff_steps(order)]
        others = {prefix + name for name in STEP_ACTIONS.values()} - set(steps)
        if cash_to_confirm(order):
            steps.insert(0, prefix + CONFIRM_PAYMENT_ACTION)
        for each in actions:
            if each.action_name in steps[:1]:
                each.variant = ActionVariant.PRIMARY
        return [each for each in actions if each.action_name not in others]

    @staticmethod
    def _steps_on_the_page(buttons: list[dict]) -> list[dict]:
        """The steps among the page's *buttons*, the primary one whatever its
        dialog, to show on the page itself where the buttons are behind "···"
        (a phone, a tablet). Each opens its dialog as Unfold's own button does
        (``unfold/helpers/tab_action.html``)."""
        return [
            {
                **button,
                "attrs": {
                    "hx-get": button["path"],
                    "hx-target": "#modal-content",
                    "hx-select": "#dialog",
                    "x-on:htmx:after:request": "openModal = true",
                },
            }
            for button in buttons
            if (dialog := button.get("dialog"))
            and (
                button["variant"] is ActionVariant.PRIMARY
                or issubclass(
                    dialog.get("form_class") or BaseDialogForm, NextStepForm
                )
            )
        ]
