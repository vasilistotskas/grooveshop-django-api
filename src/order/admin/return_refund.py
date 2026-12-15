"""The steps of a return that the order admin and the withdrawal admin share.

"Return and refund" is offered on an order (``OrderPaymentActionsMixin``) and
on an accepted withdrawal statement (``order.admin.withdrawal``): both run the
same body here, so a refund made for a statement and one made for no
statement go through one path. The restock is shared the same way: the
return dialog, "Restock returned items" and the statement's own dialog all
call :func:`restock`.

Every function takes the model admin it runs for: it writes the staff
member's message and the order's ``LogEntry`` through it.
"""

from __future__ import annotations

from collections.abc import Mapping

from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from djmoney.money import Money

from admin.displays import money
from order.enum.status import RETURN_HANDLING_STATUSES
from order.enum.withdrawal import OrderWithdrawalStatus
from order.exceptions import PaymentError
from order.models.item import RESTOCK_REASON_MAX_LENGTH, OrderItem
from order.models.order import Order
from order.models.withdrawal import OrderWithdrawal
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService
lazy from order.admin.forms import ReturnOrderForm
lazy from order.admin.order_helpers import OrderAdminHelpers

type Admin = admin.ModelAdmin | OrderAdminHelpers


def restock_open(request: HttpRequest, order_id: int | str | None) -> bool:
    """Whether goods can come back on the order: a delivered, completed or
    returned order with units not put back yet, for a user who may change
    order lines. The permission is checked here, not named in
    ``permissions=``: Unfold's system check looks a dotted permission up in
    the database, and checks must not touch it."""
    return (
        order_id is not None
        and request.user.has_perm("order.change_orderitem")
        and OrderItem.objects.filter(
            order_id=order_id,
            order__status__in=RETURN_HANDLING_STATUSES,
            refunded_quantity__lt=F("quantity"),
        ).exists()
    )


def restock(
    model_admin: Admin,
    request: HttpRequest,
    order_id: int | str,
    quantities: Mapping[int, int],
    reason: str,
    *,
    withdrawal_id: int | None = None,
) -> None:
    """Put returned units back in stock under the order lock, and say so.
    One path for the return dialog and the restock-only action: a failure
    (a status that takes no returns, units already put back, units past
    what the statement has left to restock) leaves nothing restocked and is
    shown to staff.

    With *withdrawal_id* the units are also recorded on that statement
    (``WithdrawalService.record_restock``), in the same transaction, so a
    restock never counts for a statement without being on the shelf."""
    try:
        with transaction.atomic():
            # The order lock serialises this with a cancel and with a
            # second restock; ``OrderItem.refund`` judges the status under
            # it, so the API and this action share one rule.
            order = Order.objects.select_for_update().get(pk=order_id)
            for item in OrderItem.objects.filter(
                order=order, pk__in=quantities
            ).order_by("pk"):
                item.refund(
                    quantities[item.pk],
                    performed_by=request.user,
                    reason=reason[:RESTOCK_REASON_MAX_LENGTH],
                )
            if withdrawal_id is not None:
                WithdrawalService.record_restock(
                    order, withdrawal_id, quantities
                )
            total = sum(quantities.values())
            model_admin.log_change(
                request,
                order,
                f"Restocked {total} returned unit(s): {reason}"
                + _for_statement(withdrawal_id),
            )
    except ValidationError as exc:
        # Atomic: nothing was put back, so the dialog can be retried.
        model_admin.message_user(
            request, " ".join(exc.messages), messages.ERROR
        )
    else:
        model_admin.message_user(
            request,
            ngettext(
                "Order %(order_id)s: %(count)s unit put back in stock.",
                "Order %(order_id)s: %(count)s units put back in stock.",
                total,
            )
            % {"order_id": order.id, "count": total},
            messages.SUCCESS,
        )


def return_and_refund(
    model_admin: Admin,
    request: HttpRequest,
    form: ReturnOrderForm,
) -> None:
    """Refund what the validated *form* asks for (lines, shipping or a
    goodwill amount, for the withdrawal statement it names, if any), restock
    the units when it says so, and tell staff what happened. The caller
    answers with the page to go back to.

    Money moves only through ``RefundService.refund_order``, which checks
    every figure again under the order lock and answers a refusal with a
    ``PaymentError``, never a server error."""
    order = Order.objects.get(pk=form.order.pk)
    currency = order.amount_due.currency
    statement = form.statement()
    withdrawal_id = statement.pk if statement is not None else None
    by_lines = form.by_lines()
    include_shipping = form.shipping()
    reason_code = form.cleaned_data["reason"]
    note = form.cleaned_data["note"]
    retrying = form.retrying()
    free_lines = False
    try:
        # Quoted once, here: a refund that lands meanwhile changes what the
        # lines are worth, and the service says so (a PaymentError), never a
        # server error.
        value = form.requested_amount()
        # Lines worth nothing (a free gift) move no money, only the shelf
        # (the form refuses this without the restock option).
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
                withdrawal=statement,
            )
    except PaymentError as exc:
        # The service names the exact reason (nothing left to refund, more
        # than the remainder, a line refunded past what was sold, not paid
        # through a provider, a statement that cannot take it).
        model_admin.message_user(request, str(exc), messages.ERROR)
        return
    reason = RefundService.reason_text(reason_code, note)
    if free_lines:
        restock(
            model_admin,
            request,
            order.pk,
            form.units(),
            reason,
            withdrawal_id=withdrawal_id,
        )
        _settle(model_admin, request, statement)
        return
    if result.paid_something:
        # Money moved, so staff are on record for it even when the rest was
        # declined.
        model_admin.log_change(
            request,
            order,
            f"Refunded {result.value_returned} of {requested}: {reason}"
            + _for_statement(withdrawal_id),
        )
    if result.complete and result.paid_something:
        model_admin.message_user(
            request,
            _("Order %(order_id)s refunded %(amount)s.")
            % {
                "order_id": order.id,
                "amount": money(result.value_returned.amount),
            },
            messages.SUCCESS,
        )
    elif result.paid_something:
        model_admin.message_user(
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
        model_admin.message_user(
            request,
            _("Order %(order_id)s was not refunded; see the order history.")
            % {"order_id": order.id},
            messages.ERROR,
        )
    if form.cleaned_data.get("restock"):
        if result.complete and result.paid_something:
            restock(
                model_admin,
                request,
                order.pk,
                form.units(),
                reason,
                withdrawal_id=withdrawal_id,
            )
        else:
            model_admin.message_user(
                request,
                _(
                    "The units were not put back in stock because the "
                    "refund was not made in full."
                ),
                messages.WARNING,
            )
    elif result.paid_something and restock_open(request, order.pk):
        # A refund of goods usually has the goods coming back: offer the
        # shelf next, never do it unasked (they may be damaged).
        model_admin.message_user(
            request,
            _(
                "Did the goods come back? Use "
                '"Restock returned items" to put them back in stock.'
            ),
            messages.INFO,
        )
    _settle(model_admin, request, statement)


def _settle(
    model_admin: Admin,
    request: HttpRequest,
    statement: OrderWithdrawal | None,
) -> None:
    """Move the statement to refunded when what is settled now pays for all
    of it (a refund still pending leaves it accepted), and say so. A refund
    that settled has usually moved it already (the ``refund_attempt_settled``
    receiver); a statement of lines worth nothing is moved here."""
    if statement is None:
        return
    WithdrawalService.settle_if_refunded(statement)
    statement.refresh_from_db(fields=["status"])
    if statement.status == OrderWithdrawalStatus.REFUNDED:
        model_admin.message_user(
            request,
            _("The withdrawal statement is marked as refunded."),
            messages.SUCCESS,
        )


def _for_statement(withdrawal_id: int | None) -> str:
    return (
        f" (withdrawal statement {withdrawal_id})"
        if withdrawal_id is not None
        else ""
    )
