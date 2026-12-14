"""The store's withdrawal statements (``order.withdrawals``).

A statement is what the customer sent, so nothing of it is edited. Staff
accept it, reject it with a note, or record that it was refunded; the rules
are ``WithdrawalService``'s, and no action here moves money.
"""

from collections.abc import Callable

from django import forms
from django.contrib import admin, messages
from django.http import Http404, HttpRequest, HttpResponse
from django.urls import reverse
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
from order.admin.variants import WITHDRAWAL_STATUS_VARIANT
from order.models import Order, OrderWithdrawal, OrderWithdrawalItem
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
        "staff_note",
    )
    readonly_fields = fields
    actions_detail = [
        "accept_withdrawal",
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
                'with "Return and refund" on the order.'
            ),
        ),
    )
    def accept_withdrawal(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        return self._move(
            request,
            object_id,
            WithdrawalService.accept,
            _(
                "Withdrawal accepted. No money was refunded: use "
                '"Return and refund" on the order.'
            ),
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
        return self._move(
            request,
            object_id,
            lambda withdrawal: WithdrawalService.reject(
                withdrawal, form.cleaned_data["note"]
            ),
            _("Withdrawal rejected."),
        )

    @action(
        description=_("Mark as refunded"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="payments",
        dialog=ActionDialog(
            title=_("Mark the withdrawal as refunded"),
            description=_(
                "Only records it. Refund the money first, with "
                '"Return and refund" on the order.'
            ),
        ),
    )
    def mark_withdrawal_refunded(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        return self._move(
            request,
            object_id,
            WithdrawalService.mark_refunded,
            _("Withdrawal marked as refunded."),
        )

    def _move(
        self,
        request: HttpRequest,
        object_id: str | None,
        move: Callable[[OrderWithdrawal], None],
        done: StrOrPromise,
    ) -> HttpResponse:
        withdrawal = self.get_object(request, object_id) if object_id else None
        if withdrawal is None:
            raise Http404
        try:
            move(withdrawal)
        except WithdrawalStatusError as error:
            messages.error(request, str(error))
        else:
            # Who did it: the order's history cannot say, as a staff
            # identity's id belongs to another table.
            self.log_change(request, withdrawal, str(done))
            messages.success(request, done)
        return hx_redirect(
            reverse(
                f"{self.admin_site.name}:order_orderwithdrawal_change",
                args=[withdrawal.pk],
            )
        )
