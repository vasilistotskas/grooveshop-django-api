"""The question before several orders are canceled, returned or refunded, or
shipped while one of them still waits for its voucher.

The first three write to the customer at once, the last ends the voucher's
request (``shipping.voucher_requests``), and none can be undone, so the first
press of "Run" changes nothing: it opens a page that names each order,
says what its customer gets, and names apart the chosen orders the change
leaves as they are. The page posts the same action again with
:data:`CONFIRMED` and only the orders it said would change.

Nothing here decides what happens. The action's own service checks each order
again under its lock, and the cancel also that the order is still as it was
asked about (``only_as_given``).

An answer is about what the page said. It carries each order as the page
showed it, and one whose status or payment has moved since is named and left
as it is, also when the change could still apply to it: a customer who was to
get nothing back may have paid meanwhile. What moves neither of the two and
would still change the answer (``Question.tells``: a voucher's request, a parcel
its courier delivered) is judged again under the order's lock: the change goes on
only if the page told of it (:func:`untold`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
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
from order.lifecycle.next_steps import dropped_request, why_not_sent
from order.lifecycle.service import ALLOWED_TRANSITIONS
from order.models.order import Order
from order.payments.payment_ledger import PaymentLedger, is_cash_collection
from order.payments.stored_value import StoredValues
from shipping.services import ShippingService

#: Posted once per order the page said would change, as :func:`as_shown`.
CONFIRMED = "_confirmed"

#: Posted once for each thing the page told of an order (``Question.tells``),
#: by the order's number and the thing's name.
NAMED = "_named"

#: How many orders one question is about: a page nobody reads asks nothing,
#: and its answer has to fit ``DATA_UPLOAD_MAX_NUMBER_FIELDS``.
MOST_ORDERS = 500


def as_shown(order: Order) -> str:
    """*order* by its number, its status and its payment's."""
    return f"{order.pk}:{order.status}:{order.payment_status}"


@dataclass(frozen=True, slots=True)
class Question:
    #: The action's name, which the page posts again.
    action: str
    title: StrOrPromise
    #: What the customers get; ``gets`` names the ones who get no email.
    everybody: StrOrPromise
    #: The button that does it: a plural of "%(count)d".
    button: StrOrPromise
    #: Why the order stays as it is, or None when the change applies to it.
    stays: Callable[[Order], StrOrPromise | None]
    #: What this order's customer gets besides, or what staff should know.
    gets: Callable[[Order], Sequence[StrOrPromise]]
    #: What the change must not go on without telling, by a name of its own:
    #: it can come up after the page was read (:func:`untold`).
    tells: Callable[[Order], Mapping[str, StrOrPromise]] = lambda order: {}
    #: Whether what the page has to say of an order is the whole reason to
    #: ask: with nothing to say of any, the change runs without the question.
    only_if_it_gets: bool = False


def _wrong_status(order: Order) -> str:
    return _("It is “%(status)s”.") % {"status": order.get_status_display()}


def _stays_uncanceled(order: Order) -> str | None:
    return None if order.can_be_canceled else _wrong_status(order)


def _stays_unshipped(order: Order) -> StrOrPromise | None:
    if (
        OrderStatus.SHIPPED
        not in ALLOWED_TRANSITIONS[OrderStatus(order.status)]
    ):
        return _wrong_status(order)
    return why_not_sent(order)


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
    """Whether the customer is written to, and the money, by the rules of the
    refund that follows the cancel (``OrderCancellation.refunds_on_cancel``)."""
    # The condition of ``OrderCancellation._cancel_order_locked``.
    silent = (
        [
            _(
                "No email: the order was never confirmed, so its customer "
                "was not told about it."
            )
        ]
        if order.confirmed_at is None
        else []
    )
    return silent + _money_a_cancel_moves(order)


def _money_a_cancel_moves(order: Order) -> list[str]:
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


def _delivered_parcels(order: Order) -> dict[str, str]:
    """The parcels their courier delivered, whatever number the order follows
    now."""
    return {
        f"{carrier} {number}": _(
            "%(carrier)s delivered parcel %(number)s. If the customer kept "
            "it, do not mark the order as returned: that takes the sale back."
        )
        % {"carrier": carrier, "number": number}
        for carrier, number in ShippingService.delivered_parcels(order)
    }


def _request_it_ends(order: Order) -> dict[str, StrOrPromise]:
    """The voucher still to be requested, which shipping the order ends."""
    dropped = dropped_request(order)
    return {"request": dropped[0]} if dropped else {}


CANCEL = Question(
    action="mark_as_canceled",
    title=gettext_lazy("Cancel these orders?"),
    everybody=gettext_lazy(
        "Each customer gets an email that their order was canceled, unless "
        "it says otherwise below. The products go back in stock. This cannot "
        "be undone."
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
    tells=_delivered_parcels,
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


SHIP = Question(
    action="mark_as_shipped",
    title=gettext_lazy("Mark these orders as shipped?"),
    everybody=gettext_lazy(
        "A customer is emailed once their order has a courier and a tracking "
        "number. This cannot be undone."
    ),
    button=ngettext_lazy(
        "Yes, mark %(count)d order as shipped",
        "Yes, mark %(count)d orders as shipped",
        "count",
    ),
    stays=_stays_unshipped,
    gets=lambda order: [],
    tells=_request_it_ends,
    only_if_it_gets=True,
)


def ask_first(
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Order],
    question: Question,
) -> TemplateResponse | list[Order]:
    """The page that asks, or the orders the change may run on: those the
    answered page was right about, or all of them where there is nothing to
    ask (``Question.only_if_it_gets``). None, with the reason said, when the
    change applies to no order or there are too many to ask about."""
    if CONFIRMED in request.POST:
        return _still_as_shown(model_admin, request, queryset)
    if question.only_if_it_gets and not any(
        question.tells(order) or question.gets(order) for order in queryset
    ):
        return list(queryset)
    if queryset.count() > MOST_ORDERS:
        model_admin.message_user(
            request,
            _("Choose at most %(most)d orders at a time.")
            % {"most": MOST_ORDERS},
            level="warning",
        )
        return []
    changes, stays, told = [], [], []
    for order in queryset:
        if why := question.stays(order):
            stays.append((order, why))
        else:
            tells = question.tells(order)
            told += [_named(order, name) for name in tells]
            changes.append(
                (
                    order,
                    as_shown(order),
                    [*tells.values(), *question.gets(order)],
                )
            )
    if not changes:
        for order, why in stays:
            model_admin.message_user(
                request,
                _("Order %(order_id)s skipped: %(reason)s")
                % {"order_id": order.pk, "reason": why},
                level="warning",
            )
        return []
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
            "named": NAMED,
            "told": told,
            "checkbox": ACTION_CHECKBOX_NAME,
        },
    )


def _named(order: Order, name: str) -> str:
    return f"{order.pk}:{name}"


def untold(
    request: HttpRequest, order: Order, question: Question
) -> StrOrPromise | None:
    """What *question* has to tell of *order*, which the caller holds locked,
    and staff did not read, or ``None``: it came up since the page they
    answered, or since the list was found to have nothing to tell."""
    told = request.POST.getlist(NAMED)
    return next(
        (
            sentence
            for name, sentence in question.tells(order).items()
            if _named(order, name) not in told
        ),
        None,
    )


def _still_as_shown(
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Order],
) -> list[Order]:
    """The orders that are as the page showed them; the others are named.

    The page posts back to the list as it was filtered, so an order that no
    longer matches the filter is not in *queryset* any more: it is found by
    the answer that asks for it."""
    answers = request.POST.getlist(CONFIRMED)
    now = {as_shown(order): order for order in queryset}
    moved = [each.partition(":")[0] for each in answers if each not in now]
    if moved:
        model_admin.message_user(
            request,
            ngettext(
                "Order %(orders)s changed while you were being asked and was "
                "left as it is. Look at it again.",
                "Orders %(orders)s changed while you were being asked and "
                "were left as they are. Look at them again.",
                len(moved),
            )
            % {"orders": ", ".join(f"#{pk}" for pk in moved if pk.isdecimal())},
            level="warning",
        )
    # These very instances: read again, one that moved since would pass for
    # the one that was asked about.
    return [now[each] for each in answers if each in now]
