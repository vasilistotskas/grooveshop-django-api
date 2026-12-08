"""The order admin's payment actions."""

from django import urls
from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money
from unfold.dataclasses import ActionDialog
from unfold.decorators import action

from admin.displays import money
from admin.responses import hx_redirect
from order.accounting import credit_allocation
from order.accounting.chargebacks import (
    ChargebackDecisionError,
    decide_chargebacks,
)
from order.admin.forms import (
    ChargebackDecisionForm,
    ConfirmPaymentForm,
    RecordRefundOutcomeForm,
    ReturnOrderForm,
)
from order.admin.order_helpers import OrderAdminHelpers
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.exceptions import PaymentError
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.payment_ledger import PaymentLedger
from order.refunds import refund_reconciliation
from order.refunds.service import RefundService
from pay_way.enum.settlement import PaySettlement


class OrderPaymentActionsMixin(OrderAdminHelpers):
    """The order admin's payment actions: confirming a transfer, refunds,
    receipt differences and chargebacks, each with the permission it
    names."""

    @action(
        description=_("Confirm payment received"),
        icon="payments",
        permissions=["change", "confirm_payment"],
        dialog=ActionDialog(
            title=_("Confirm the bank transfer arrived"),
            description=_(
                "Records the transfer on the order's payment ledger and "
                "marks the order paid. Who confirmed it, when and how much "
                "is kept on the order. Only for a bank-transfer order that "
                "is still waiting for its payment."
            ),
            form_class=ConfirmPaymentForm,
        ),
    )
    def confirm_offline_payment(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        order = Order.objects.get(pk=object_id)
        amount = Money(form.cleaned_data["amount"], order.amount_due.currency)
        try:
            OfflineSettlementService.confirm_offline_payment(
                order,
                amount=amount,
                reference=form.cleaned_data["reference"],
                confirmed_by=request.user.email,
                note=form.cleaned_data["note"],
            )
        except PaymentError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.log_change(
                request,
                order,
                f"Confirmed the bank transfer {form.cleaned_data['reference']}"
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
        """Offered only where it applies: a bank-transfer order still
        waiting for its payment. Anything else is refused here too, so a
        forged request for another order does nothing."""
        return (
            object_id is not None
            and Order.objects.filter(
                pk=object_id,
                payment_status=PaymentStatus.PENDING,
                pay_way__settlement=PaySettlement.OFFLINE_TRANSFER,
            ).exists()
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
        order = Order.objects.get(pk=object_id)
        currency = order.amount_due.currency
        by_lines = form.by_lines()
        include_shipping = form.shipping()
        reason_code = form.cleaned_data["reason"]
        note = form.cleaned_data["note"]
        retrying = form.retrying()
        free_lines = False
        try:
            # Quoted once, here: a refund that lands meanwhile changes what
            # the lines are worth, and the service says so (a PaymentError),
            # never a server error.
            value = form.requested_amount()
            # Lines worth nothing (a free gift) move no money, only the
            # shelf (the form refuses this without the restock option).
            free_lines = by_lines and value == 0
            if not free_lines:
                requested = Money(value, currency)
                result = RefundService.refund_order(
                    order,
                    amount=None if by_lines else requested,
                    reason=note,
                    reason_code=reason_code,
                    repayment_reference=form.cleaned_data.get(
                        "repayment_reference", ""
                    ),
                    lines=() if retrying else form.lines(),
                    include_shipping=False if retrying else include_shipping,
                    retry_request_id=(
                        form.pending.request_id if retrying else None
                    ),
                )
        except PaymentError as exc:
            # The service names the exact reason (nothing left to refund,
            # more than the remainder, a line refunded past what was sold,
            # not paid through a provider).
            self.message_user(request, str(exc), messages.ERROR)
        else:
            reason = RefundService.reason_text(reason_code, note)
            if free_lines:
                self._restock(request, order.pk, form.units(), reason)
                return HttpResponse(
                    headers={
                        "HX-Redirect": urls.reverse(
                            "admin:order_order_change", args=[object_id]
                        ),
                    }
                )
            if result.paid_something:
                # Money moved, so staff are on record for it even when the
                # rest was declined.
                self.log_change(
                    request,
                    order,
                    f"Refunded {result.value_returned} of {requested}: "
                    f"{reason}",
                )
            if result.complete and result.paid_something:
                self.message_user(
                    request,
                    _("Order %(order_id)s refunded %(amount)s.")
                    % {
                        "order_id": order.id,
                        "amount": money(result.value_returned.amount),
                    },
                    messages.SUCCESS,
                )
            elif result.paid_something:
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s: %(refunded)s of %(requested)s "
                        "refunded; the rest was declined: %(reason)s"
                    )
                    % {
                        "order_id": order.id,
                        "refunded": money(result.value_returned.amount),
                        "requested": money(requested.amount),
                        "reason": (result.declined or {}).get("error", ""),
                    },
                    messages.ERROR,
                )
            else:
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s was not refunded; see the order "
                        "history."
                    )
                    % {"order_id": order.id},
                    messages.ERROR,
                )
            if form.cleaned_data.get("restock"):
                if result.complete and result.paid_something:
                    self._restock(request, order.pk, form.units(), reason)
                else:
                    self.message_user(
                        request,
                        _(
                            "The units were not put back in stock because "
                            "the refund was not made in full."
                        ),
                        messages.WARNING,
                    )
            elif result.paid_something and self.has_restock_permission(
                request, object_id
            ):
                # A refund of goods usually has the goods coming back: offer
                # the shelf next, never do it unasked (they may be damaged).
                self.message_user(
                    request,
                    _(
                        "Did the goods come back? Use "
                        '"Restock returned items" to put them back in stock.'
                    ),
                    messages.INFO,
                )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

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
        declined (the "Canceled orders to refund" worklist)."""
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
            credit_allocation.acknowledge_uncovered(order, user=request.user)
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
            and credit_allocation.uncovered_orders()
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
