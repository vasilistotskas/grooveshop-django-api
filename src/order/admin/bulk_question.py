"""The question before several orders are canceled, returned or refunded.

These three write to the customer at once and none can be undone, so the
first press of "Run" changes nothing: it opens a page that names each order,
says what its customer gets, and names apart the chosen orders the change
leaves as they are. The page posts the same action again with
:data:`CONFIRMED` and only the orders it said would change.

Nothing here decides what happens. The action's own service checks each order
again under its lock, so an order that moved on in between is reported as
skipped.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.db.models import QuerySet
from django.http import HttpRequest
from django.template.response import TemplateResponse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, ngettext_lazy
from django_stubs_ext import StrOrPromise

from admin.displays import money
from order.enum.status import OrderStatus
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.service import ALLOWED_TRANSITIONS
from order.models.order import Order
from order.payments.payment_ledger import PaymentLedger, is_cash_collection
from order.payments.stored_value import StoredValues

CONFIRMED = "_confirmed"


@dataclass(frozen=True, slots=True)
class Question:
    #: The action's name, which the page posts again.
    action: str
    title: StrOrPromise
    #: What every one of the customers gets, whatever the order.
    everybody: StrOrPromise
    #: The button that does it: a plural of "%(count)d".
    button: StrOrPromise
    #: Why the order stays as it is, or None when the change applies to it.
    stays: Callable[[Order], str | None]
    #: What this order's customer gets besides.
    gets: Callable[[Order], list[str]]


def _wrong_status(order: Order) -> str:
    return _("It is “%(status)s”.") % {"status": order.get_status_display()}


def _stays_uncanceled(order: Order) -> str | None:
    return None if order.can_be_canceled else _wrong_status(order)


def _stays_unreturned(order: Order) -> str | None:
    if OrderStatus.RETURNED in ALLOWED_TRANSITIONS[OrderStatus(order.status)]:
        return None
    return _wrong_status(order)


def _stays_unrefunded(order: Order) -> str | None:
    if (
        OrderStatus.REFUNDED
        not in ALLOWED_TRANSITIONS[OrderStatus(order.status)]
    ):
        return _wrong_status(order)
    if PaymentLedger.refund_open(order):
        return _("Its payment has not gone back yet: refund it first.")
    return None


def _a_cancel_gives(order: Order) -> list[str]:
    """The money of the canceled order, by the rules of the refund that
    follows the cancel (``OrderCancellation.refunds_on_cancel``)."""
    held = PaymentLedger.refundable(order)
    if not order.is_paid and not held:
        gets = [_("Nothing has been paid, so no money goes back.")]
    elif PaymentLedger.dispute_open(order, order.metadata):
        gets = [
            _(
                "No money for now: a dispute is open on the payment. Refund "
                "it once the dispute closes."
            )
        ]
    elif OrderCancellation.refunds_on_cancel(order) and not any(
        is_cash_collection(charge)
        for charge, _left in PaymentLedger.balances(order)
    ):
        gets = [
            _("%(amount)s goes back the way it was paid.")
            % {"amount": money(held)}
            if held
            else _("The payment goes back the way it was paid.")
        ]
    elif held:
        gets = [
            _(
                "%(amount)s was paid to you directly: you have to give it "
                "back yourself."
            )
            % {"amount": money(held)}
        ]
    else:
        gets = []
    stored = StoredValues.stored_value_refundable(order)
    if stored:
        gets.append(
            _("%(amount)s goes back onto their gift card or points.")
            % {"amount": money(stored)}
        )
    return gets


def _money_still_held(order: Order) -> list[str]:
    held = PaymentLedger.refundable_value(order)
    if not held:
        return []
    return [
        _("%(amount)s of theirs stays with you until you refund it.")
        % {"amount": money(held)}
    ]


CANCEL = Question(
    action="mark_as_canceled",
    title=gettext_lazy("Cancel these orders?"),
    everybody=gettext_lazy(
        "Each customer gets an email that their order was canceled. The "
        "products go back in stock. This cannot be undone."
    ),
    button=ngettext_lazy(
        "Yes, cancel %(count)d order", "Yes, cancel %(count)d orders", "count"
    ),
    stays=_stays_uncanceled,
    gets=_a_cancel_gives,
)
RETURN = Question(
    action="mark_as_returned",
    title=gettext_lazy("Mark these orders as returned?"),
    everybody=gettext_lazy(
        "Each customer gets an email that their order came back to the "
        "store. No money goes back and no product goes back in stock: do "
        "both from the order's own page. This cannot be undone."
    ),
    button=ngettext_lazy(
        "Yes, mark %(count)d order as returned",
        "Yes, mark %(count)d orders as returned",
        "count",
    ),
    stays=_stays_unreturned,
    gets=_money_still_held,
)
REFUND = Question(
    action="mark_as_refunded",
    title=gettext_lazy("Close these orders as refunded?"),
    everybody=gettext_lazy(
        "Each customer gets an email that their order was refunded. This "
        "moves no money: it closes orders whose money has already gone "
        "back. This cannot be undone."
    ),
    button=ngettext_lazy(
        "Yes, close %(count)d order as refunded",
        "Yes, close %(count)d orders as refunded",
        "count",
    ),
    stays=_stays_unrefunded,
    gets=lambda order: [],
)


def ask_first(
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Order],
    question: Question,
) -> TemplateResponse | None:
    """The page that asks, or None when the change may run: the page was
    answered, or the change applies to none of the orders and the action has
    only to say why."""
    if CONFIRMED in request.POST:
        _report_the_missing(model_admin, request, queryset)
        return None
    changes, stays = [], []
    for order in queryset:
        if why := question.stays(order):
            stays.append((order, why))
        else:
            changes.append((order, question.gets(order)))
    if not changes:
        return None
    return TemplateResponse(
        request,
        "admin/order/bulk_question.html",
        {
            **model_admin.admin_site.each_context(request),
            "opts": model_admin.model._meta,
            "title": question.title,
            "everybody": question.everybody,
            "button": question.button % {"count": len(changes)},
            "action": question.action,
            "changes": changes,
            "stays": stays,
            "back": request.get_full_path(),
            "confirmed": CONFIRMED,
            "checkbox": ACTION_CHECKBOX_NAME,
        },
    )


def _report_the_missing(
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Order],
) -> None:
    """The page posts back to the list as it was filtered. An order that no
    longer matches the filter (its status moved while the page was open) is
    not in *queryset* any more, and nothing else would say so."""
    asked = set(request.POST.getlist(ACTION_CHECKBOX_NAME))
    missing = len(asked) - queryset.count()
    if missing > 0:
        model_admin.message_user(
            request,
            ngettext(
                "%(count)d order changed while you were being asked and was "
                "left as it is.",
                "%(count)d orders changed while you were being asked and "
                "were left as they are.",
                missing,
            )
            % {"count": missing},
            level="warning",
        )
