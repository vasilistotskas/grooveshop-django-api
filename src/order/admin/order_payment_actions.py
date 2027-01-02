"""The order admin's payment actions."""

import functools
from collections.abc import Callable

from django import urls
from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money
from unfold.dataclasses import ActionDialog
from unfold.decorators import action

from admin.displays import format_dt
from admin.responses import hx_redirect
from order.accounting.chargebacks import (
    ChargebackDecisionError,
    decide_chargebacks,
)
from order.accounting.credit_allocation import blockers as credit_blockers
from order.admin import return_refund
from order.admin.change_pay_way_form import ChangePayWayForm
from order.admin.confirm_payment_form import ConfirmPaymentForm
from order.admin.forms import (
    ChargebackDecisionForm,
    RecordRefundOutcomeForm,
    ReturnOrderForm,
)
from order.admin.order_helpers import OrderAdminHelpers
from order.enum.payment_transaction import PaymentTransactionKind
from order.exceptions import PaymentError, PayWayNotChangedError
from order.lifecycle import pay_way_change
from order.lifecycle.next_steps import CONFIRM_PAYMENT
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.payment_ledger import PaymentLedger
from order.refunds import refund_reconciliation


def or_say(why_not: Callable[[Order], StrOrPromise | None]):
    """Over ``@action``: an order the dialog does not fit (any more: a courier
    reported its cash, or its customer paid, while staff had its page open)
    gets why, which the refused permission of a dialog would not show them."""

    def decorate(view: Callable[..., HttpResponse]):
        @functools.wraps(view)
        def opened(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
            if not self.has_change_permission(request):
                return view(self, request, *args, **kwargs)
            order = get_object_or_404(
                Order.objects.select_related("pay_way", "shipping_provider"),
                pk=kwargs["object_id"],
            )
            why = why_not(order)
            if why is None:
                return view(self, request, *args, **kwargs)
            if request.method == "GET":
                return self._say_why_not(request, why, order.pk)
            self.message_user(request, why, messages.ERROR)
            return hx_redirect(self._order_change_url(order.pk))

        return opened

    return decorate


class OrderPaymentActionsMixin(OrderAdminHelpers):
    """The order admin's payment actions: confirming a payment, changing how
    the order is paid, refunds, receipt differences and chargebacks, each with
    the permission it names."""

    @or_say(OfflineSettlementService.why_not_confirmed)
    @action(
        description=CONFIRM_PAYMENT,
        icon="payments",
        permissions=["change", "confirm_payment"],
        dialog=ActionDialog(
            title=CONFIRM_PAYMENT,
            form_class=ConfirmPaymentForm,
        ),
    )
    def confirm_offline_payment(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        order = Order.objects.get(pk=object_id)
        amount = Money(form.cleaned_data["amount"], order.amount_due.currency)
        staff = request.user
        assert staff.is_authenticated
        try:
            OfflineSettlementService.confirm_offline_payment(
                order,
                amount=amount,
                reference=form.cleaned_data["reference"],
                courier=form.cleaned_data.get("courier", ""),
                confirmed_by=staff.email,
                note=form.cleaned_data["note"],
            )
        except PaymentError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.log_change(
                request,
                order,
                f"Confirmed the payment {form.cleaned_data['reference']}"
                f" of {amount}",
            )
            self.message_user(
                request,
                _("Order %(order_id)s is marked paid.")
                % {"order_id": order.id},
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    def has_confirm_payment_permission(self, request, object_id=None):
        """Offered only where it applies
        (``OfflineSettlementService.why_not_confirmed``)."""
        order = (
            Order.objects.select_related("pay_way").filter(pk=object_id).first()
            if object_id is not None
            else None
        )
        return (
            order is not None
            and OfflineSettlementService.why_not_confirmed(order) is None
        )

    @or_say(pay_way_change.why_not_changed)
    @action(
        description=_("Change payment method"),
        icon="swap_horiz",
        permissions=["change", "change_pay_way"],
        dialog=ActionDialog(
            title=_("Change how this order is paid"),
            form_class=ChangePayWayForm,
            form_submit_text=_("Change payment method"),
        ),
    )
    def change_pay_way(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        staff = request.user
        assert staff.is_authenticated
        try:
            change = pay_way_change.change_pay_way(
                form.order.pk,
                int(form.cleaned_data["pay_way"]),
                by=staff.email,
            )
        except PayWayNotChangedError as why:
            self.message_user(request, str(why), messages.ERROR)
        else:
            self.log_change(
                request,
                change.order,
                [{"changed": {"fields": ["Payment Method"]}}],
            )
            self.message_user(
                request, self._what_follows(change), messages.SUCCESS
            )
        return hx_redirect(self._order_change_url(form.order.pk))

    @staticmethod
    def _what_follows(change: pay_way_change.PayWayChange) -> StrOrPromise:
        values = {
            "order_id": change.order.pk,
            "pay_way": change.pay_way.display_name,
            "time": format_dt(change.order.payment_hold_expires_at),
        }
        if pay_way_change.is_online(change.pay_way):
            return (
                _(
                    "Order %(order_id)s is now paid with “%(pay_way)s”. Tell "
                    "the customer to pay it from the order's page until "
                    "%(time)s."
                )
                % values
            )
        if change.announced:
            return (
                _(
                    "Order %(order_id)s is now paid with “%(pay_way)s” and "
                    "confirmed. The customer and your team get its emails."
                )
                % values
            )
        return (
            _(
                "Order %(order_id)s is now paid with “%(pay_way)s”. Tell the "
                "customer: no email is sent about it."
            )
            % values
        )

    def has_change_pay_way_permission(self, request, object_id=None):
        """Offered only where it applies
        (``pay_way_change.why_not_changed``)."""
        order = (
            Order.objects.select_related("pay_way", "shipping_provider")
            .filter(pk=object_id)
            .first()
            if object_id is not None
            else None
        )
        return (
            order is not None and pay_way_change.why_not_changed(order) is None
        )

    @action(
        description=_("Return and refund"),
        icon="currency_exchange",
        permissions=["change", "refund"],
        dialog=ActionDialog(
            title=_("Return and refund"),
            description=_(
                "Pick the lines that came back, with their units, and "
                "whether the shipping goes back too: they are refunded for "
                "what they were sold for, and their credit document carries "
                "their VAT rates. Or give a goodwill amount instead. Pays "
                "back through the payment provider, or records the cash on "
                "delivery you paid back yourself; a part refund can be "
                "followed by more. The order status is not changed."
            ),
            form_class=ReturnOrderForm,
        ),
    )
    def refund_payment(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        return_refund.return_and_refund(self, request, form)
        return hx_redirect(self._order_change_url(object_id))

    def has_decide_chargeback_permission(self, request, object_id=None):
        """Offered where a lost dispute exists, whatever has been decided
        so far: the service refuses a change that has gone too far."""
        return (
            object_id is not None
            and PaymentTransaction.objects.filter(
                order_id=object_id, kind=PaymentTransactionKind.CHARGEBACK
            ).exists()
        )

    def has_refund_permission(self, request, object_id=None):
        """Money moves from here, so only where money can still be refunded
        (``PaymentLedger.refund_open``), whatever the order's status: a return, a
        goodwill refund, or a canceled order whose automatic refund was
        declined (the "Closed orders to refund" worklist)."""
        order = (
            Order.objects.filter(pk=object_id).first()
            if object_id is not None
            else None
        )
        return order is not None and PaymentLedger.refund_open(order)

    @action(
        description=_("Record refund outcome"),
        icon="fact_check",
        permissions=["change", "record_refund_outcome"],
        dialog=ActionDialog(
            title=_("Record refund outcome"),
            description=_(
                "A refund was sent to the payment provider and its result "
                "is still not known after the automatic lookup. Check the "
                "provider's dashboard and record whether it was made. It "
                "holds its money until you do."
            ),
            form_class=RecordRefundOutcomeForm,
        ),
    )
    def record_refund_outcome(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        attempt = form.cleaned_data["attempt"]
        settled = (
            form.cleaned_data["outcome"]
            == RecordRefundOutcomeForm.OUTCOME_SETTLED
        )
        try:
            refund_reconciliation.record_outcome(
                attempt,
                user=request.user,
                settled=settled,
                reference=form.cleaned_data["reference"],
            )
        except PaymentError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.log_change(
                request,
                attempt.order,
                f"Recorded the refund of {attempt.amount} as "
                f"{'made' if settled else 'not made'}",
            )
            self.message_user(
                request,
                _("The refund outcome is recorded."),
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    def has_record_refund_outcome_permission(self, request, object_id=None):
        """Offered where the automatic lookup asked the provider about an
        overdue refund and could not decide it."""
        return (
            object_id is not None
            and RefundAttempt.objects.awaiting_staff()
            .filter(order_id=object_id)
            .exists()
        )

    @action(
        description=_("Acknowledge receipt differences"),
        icon="task_alt",
        permissions=["change", "acknowledge_uncovered"],
        dialog=ActionDialog(
            title=_("Acknowledge receipt differences"),
            description=_(
                "Clears the dashboard alerts for money refunded past the receipt "
                "and for goods the customer kept that the receipt lacks. It is "
                "recorded in the order's history with your name. Use it once you "
                "have settled the difference with your accountant."
            ),
        ),
    )
    def acknowledge_uncovered(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Clear the dashboard alerts for money refunded past the receipt
        and for a receipt short of goods the customer kept: staff looked at
        the order's history and settled it with the accountant. Recorded in
        the order's history with who did it."""
        order = Order.objects.get(pk=object_id)
        with transaction.atomic():
            Order.objects.select_for_update().get(pk=order.pk)
            credit_blockers.acknowledge_uncovered(order, user=request.user)
        self.log_change(
            request,
            order,
            "Acknowledged the money beyond, or goods short of, the receipt",
        )
        messages.success(
            request,
            _(
                "The money beyond the receipt and the goods short of it "
                "are acknowledged."
            ),
        )
        return hx_redirect(self._order_change_url(object_id))

    def has_acknowledge_uncovered_permission(self, request, object_id=None):
        """Offered while the order has refunded money past its receipt,
        or a receipt short of goods, that nobody acknowledged."""
        return (
            object_id is not None
            and credit_blockers.uncovered_orders()
            .filter(order_id=object_id)
            .exists()
        )

    @action(
        description=_("Settle chargeback (goods)"),
        icon="gavel",
        permissions=["change", "decide_chargeback"],
        dialog=ActionDialog(
            title=_("Settle chargeback"),
            description=_(
                "A lost dispute took money back; say whether the goods "
                "came back. Returned or not delivered credits the receipt "
                "(retail credit document), as a refund does. The customer "
                "keeping the goods leaves the sale as it is."
            ),
            form_class=ChargebackDecisionForm,
        ),
    )
    def decide_chargeback(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        order = Order.objects.get(pk=object_id)
        try:
            changed = decide_chargebacks(
                order.pk, goods_returned=form.goods_returned, user=request.user
            )
        except ChargebackDecisionError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            if changed:
                self.log_change(
                    request,
                    order,
                    "Chargeback goods returned"
                    if form.goods_returned
                    else "Chargeback goods kept by the customer",
                )
            self.message_user(
                request,
                _("Order %(order_id)s: the chargeback is settled.")
                % {"order_id": order.id}
                if changed
                else _("Order %(order_id)s: nothing to change.")
                % {"order_id": order.id},
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )
