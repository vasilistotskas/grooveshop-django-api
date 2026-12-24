"""The store's withdrawal statements (``order.withdrawals``).

A statement is what the customer sent, so nothing of it is edited. Staff
accept it, reject it with a note, refund it, or record that its refund was
made; the rules are ``WithdrawalService``'s. The one action that moves money
is "Refund this statement", which is the order's "Return and refund"
(``order.admin.return_refund``) fixed to the statement's own lines.
"""

from collections.abc import Callable

from django import forms, urls
from django.contrib import admin, messages
from django.http import Http404, HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    MultipleChoicesDropdownFilter,
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminTextareaWidget

from admin.base import BaseModelAdmin
from admin.displays import change_link, choice_label
from admin.responses import hx_redirect
from order.admin import return_refund
from order.admin.forms import ReturnOrderForm
from order.admin.variants import WITHDRAWAL_STATUS_VARIANT
from order.enum.withdrawal import OrderWithdrawalStatus
from order.models import Order, OrderItem, OrderWithdrawal, OrderWithdrawalItem
from order.payments.payment_ledger import PaymentLedger
from order.refunds.refund_lines import statement_refund_room
from order.withdrawals.service import (
    WithdrawalService,
    WithdrawalStatusError,
)


class RejectWithdrawalForm(BaseDialogForm):
    note = forms.CharField(
        label=_("Why it is rejected"),
        widget=UnfoldAdminTextareaWidget,
        help_text=_(
            "Kept on the statement for your team. The customer is not "
            "emailed: tell them yourself."
        ),
    )


class RefundWithdrawalForm(ReturnOrderForm):
    """The "Refund this statement" dialog: the order's "Return and refund"
    for one statement. Only the statement's lines are offered, each filled
    in with the units the refunds made for it have left to pay; the
    statement is fixed, and a goodwill amount and a retry (neither can be
    made for a statement) are not offered. The shipping is a choice, off by
    default: a withdrawal returns it only when the store says so."""

    def __init__(self, request, object_id=None, *args, **kwargs):
        # The dialog is opened on the statement; the form is the order's.
        self._statement = OrderWithdrawal.objects.get(pk=object_id)
        super().__init__(request, self._statement.order_id, *args, **kwargs)
        # A statement is refunded by its lines, once: no goodwill amount, and
        # the retry of an earlier refund is the order's own dialog.
        del self.fields["amount"]
        self.fields.pop("retry_pending", None)
        self.pending = None
        for item in self.items:
            line = self.fields[self.field_name(item)]
            assert isinstance(line, forms.IntegerField)
            line.initial = line.max_value
            line.help_text = _(
                "Units of the statement still to refund: %(left)s"
            ) % {"left": line.max_value}

    def _offer_statement(self) -> None:
        self._rooms = {
            self._statement.pk: statement_refund_room(
                self._statement.order, self._statement
            )
        }
        del self.fields["withdrawal"]

    def _offered_units(self, item: OrderItem, left: int) -> int:
        return min(left, self._rooms[self._statement.pk].get(item.pk, 0))

    def statement(self) -> OrderWithdrawal:
        return self._statement


class OrderWithdrawalItemInline(TabularInline):
    model = OrderWithdrawalItem
    extra = 0
    max_num = 0
    can_delete = False
    fields = ("product", "quantity")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("order_item")

    @admin.display(description=_("Product"))
    def product(self, obj):
        return obj.order_item.product_name


@admin.register(OrderWithdrawal)
class OrderWithdrawalAdmin(BaseModelAdmin):
    list_display = (
        "id",
        "order_link",
        "full_name",
        "status_label",
        "submitted_at",
    )
    list_filter = (
        ("status", MultipleChoicesDropdownFilter),
        ("submitted_at", RangeDateTimeFilter),
        ("order", AutocompleteSelectFilter),
    )
    search_fields = ("=order__id", "full_name", "email")
    ordering = ("-submitted_at", "-id")
    inlines = (OrderWithdrawalItemInline,)
    fields = (
        "order_link",
        "full_name",
        "email",
        "reason",
        "submitted_at",
        "status",
        "refunded_by",
        "staff_note",
    )
    readonly_fields = fields
    actions_detail = [
        "accept_withdrawal",
        "refund_withdrawal",
        "reject_withdrawal",
        "mark_withdrawal_refunded",
    ]

    status_label = choice_label("status", variants=WITHDRAWAL_STATUS_VARIANT)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        # The record that the customer withdrew, and when.
        return False

    @admin.display(description=_("Order"))
    def order_link(self, obj):
        return change_link(
            self.admin_site, Order, obj.order_id, f"#{obj.order_id}"
        )

    @action(
        description=_("Accept"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="check_circle",
        dialog=ActionDialog(
            title=_("Accept the withdrawal"),
            description=_(
                "Pays nothing back. Once the goods are back, refund them "
                'with "Refund this statement" on this page.'
            ),
        ),
    )
    def accept_withdrawal(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        def accept(withdrawal: OrderWithdrawal) -> StrOrPromise:
            if WithdrawalService.accept(withdrawal):
                return _(
                    "Withdrawal accepted and marked as refunded: its items "
                    "were already refunded in full."
                )
            return _(
                "Withdrawal accepted. No money was refunded: use "
                '"Refund this statement".'
            )

        return self._move(request, object_id, accept)

    @action(
        description=_("Refund this statement"),
        permissions=["change", "refund_withdrawal"],
        variant=ActionVariant.SUCCESS,
        icon="currency_exchange",
        dialog=ActionDialog(
            title=_("Refund this statement"),
            description=_(
                "Pick the units to pay back: they are refunded for what "
                'they were sold for, as in "Return and refund" on the '
                "order, and the refund is kept with this statement. Once the "
                "whole statement is paid back it is marked as refunded."
            ),
            form_class=RefundWithdrawalForm,
        ),
    )
    def refund_withdrawal(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        return_refund.return_and_refund(self, request, form)
        return hx_redirect(self._statement_url(object_id))

    def has_refund_withdrawal_permission(self, request, object_id=None):
        """Offered for an accepted statement that still has units to pay for
        and where money can still be refunded, to whoever may change the
        order. Anything else is refused here too, so a forged request for
        another statement does nothing."""
        statement = (
            OrderWithdrawal.objects.select_related("order")
            .filter(pk=object_id)
            .first()
            if object_id is not None
            else None
        )
        return (
            statement is not None
            and statement.status == OrderWithdrawalStatus.ACCEPTED
            and request.user.has_perm("order.change_order")
            and PaymentLedger.refund_open(statement.order)
            and any(statement_refund_room(statement.order, statement).values())
        )

    @action(
        description=_("Reject"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
        dialog=ActionDialog(
            title=_("Reject the withdrawal"),
            description=_(
                "For a statement that does not count, for example one sent "
                "after the period or for goods that cannot be returned."
            ),
            form_class=RejectWithdrawalForm,
        ),
    )
    def reject_withdrawal(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        def reject(withdrawal: OrderWithdrawal) -> StrOrPromise:
            WithdrawalService.reject(withdrawal, form.cleaned_data["note"])
            return _("Withdrawal rejected.")

        return self._move(request, object_id, reject)

    @action(
        description=_("Mark as refunded"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="payments",
        dialog=ActionDialog(
            title=_("Mark the withdrawal as refunded"),
            description=_(
                'Only records it, for money paid back outside "Refund this '
                'statement", for example a refund made in the payment '
                "provider's dashboard: check that it went back first. A "
                'refund made with "Refund this statement" marks the '
                "statement by itself once it settles, also when its result "
                "arrives later."
            ),
        ),
    )
    def mark_withdrawal_refunded(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        def mark_refunded(withdrawal: OrderWithdrawal) -> StrOrPromise:
            WithdrawalService.mark_refunded(withdrawal)
            return _("Withdrawal marked as refunded.")

        return self._move(request, object_id, mark_refunded)

    def _move(
        self,
        request: HttpRequest,
        object_id: str | None,
        move: Callable[[OrderWithdrawal], StrOrPromise],
    ) -> HttpResponse:
        withdrawal = self.get_object(request, object_id) if object_id else None
        if withdrawal is None:
            raise Http404
        try:
            done = move(withdrawal)
        except WithdrawalStatusError as error:
            messages.error(request, str(error))
        else:
            # Who did it: the order's history cannot say, as a staff
            # identity's id belongs to another table.
            self.log_change(request, withdrawal, str(done))
            messages.success(request, done)
        return hx_redirect(self._statement_url(withdrawal.pk))

    def _statement_url(self, object_id) -> str:
        return urls.reverse(
            f"{self.admin_site.name}:order_orderwithdrawal_change",
            args=[object_id],
        )
