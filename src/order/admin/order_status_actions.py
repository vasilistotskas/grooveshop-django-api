"""The order admin's status, stock and shipping actions."""

import logging

from django import urls
from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.enums import ActionVariant

from admin.displays import money
from order.admin import bulk_question, return_refund
from order.admin.forms import RestockReturnedForm
from order.admin.order_helpers import OrderAdminHelpers
from order.enum.status import OrderStatus
from order.exceptions import (
    InvalidStatusTransitionError,
    OrderCancellationError,
    RefundOutstandingError,
)
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.next_steps import why_not_sent
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.shipment_cancel import (
    SHIPMENT_CANCEL_PENDING_FLAG,
    SHIPMENT_CANCEL_UNANSWERED_KEY,
    shipment_cancel_wait_minutes,
)
from order.models.order import Order
from order.tasks.shipping_email import (
    shipped_email_waits,
)
from shipping.services import ShippingService

logger = logging.getLogger(__name__)


def _why_not(refusal: InvalidStatusTransitionError) -> str:
    """Why the order does not take that status, in the store's own words."""
    status = OrderStatus(refusal.current_status).label
    if not refusal.allowed:
        return _("It is “%(status)s”, which does not change any more.") % {
            "status": status
        }
    return _("It is “%(status)s” and can only become: %(allowed)s.") % {
        "status": status,
        "allowed": ", ".join(
            str(OrderStatus(each).label) for each in refusal.allowed
        ),
    }


class OrderStatusActionsMixin(OrderAdminHelpers):
    """The order admin's status, stock and shipping actions."""

    @action(
        description=_("Mark selected orders as processing"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="play_arrow",
    )
    def mark_as_processing(self, request, queryset):
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.PROCESSING,
            _("Order %(order_id)s marked as processing"),
        )

    @action(
        description=_("Mark selected orders as shipped"),
        permissions=["change"],
        variant=ActionVariant.INFO,
        icon="local_shipping",
    )
    def mark_as_shipped(self, request, queryset):
        answer = bulk_question.ask_first(
            self, request, queryset, bulk_question.SHIP
        )
        if isinstance(answer, HttpResponse):
            return answer
        self._bulk_update_status(
            request,
            answer,
            OrderStatus.SHIPPED,
            _("Order %(order_id)s marked as shipped"),
            question=bulk_question.SHIP,
        )

    @action(
        description=_("Mark selected orders as delivered"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
    )
    def mark_as_delivered(self, request, queryset):
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.DELIVERED,
            _("Order %(order_id)s marked as delivered"),
        )

    @action(
        description=_("Mark selected orders as completed"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="task_alt",
    )
    def mark_as_completed(self, request, queryset):
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.COMPLETED,
            _("Order %(order_id)s marked as completed"),
        )

    @action(
        description=_("Mark selected orders as returned"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="assignment_return",
    )
    def mark_as_returned(self, request, queryset):
        # Stock is deliberately untouched: the goods come back days later
        # and may be damaged, so restocking is a staff decision on the
        # physical parcel (docs/order/shipping-acs.md §5.1).
        answer = bulk_question.ask_first(
            self, request, queryset, bulk_question.RETURN
        )
        if isinstance(answer, HttpResponse):
            return answer
        self._bulk_update_status(
            request,
            answer,
            OrderStatus.RETURNED,
            _("Order %(order_id)s marked as returned"),
            question=bulk_question.RETURN,
        )

    @action(
        description=_("Mark selected orders as refunded"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="currency_exchange",
    )
    def mark_as_refunded(self, request, queryset):
        # The order status only; the money moves through the "Refund"
        # action (``OrderPaymentActionsMixin.refund_payment``, which calls
        # ``RefundService.refund_order``) or the provider's refund webhook,
        # neither of which changes ``status``
        # (docs/order/payments.md §4.2).
        answer = bulk_question.ask_first(
            self, request, queryset, bulk_question.REFUND
        )
        if isinstance(answer, HttpResponse):
            return answer
        self._bulk_update_status(
            request,
            answer,
            OrderStatus.REFUNDED,
            _("Order %(order_id)s marked as refunded"),
            question=bulk_question.REFUND,
        )

    def _bulk_update_status(
        self, request, orders, target_status, success_message, *, question=None
    ):
        """*question*: the one staff answered before this change, for a change
        that asks one."""
        # No outer ``transaction.atomic``: ``update_order_status`` is atomic
        # per row, so a batch-wide rollback would undo successful updates
        # just because one selected row is in a terminal/invalid state.
        # ``update_order_status`` raises ``InvalidStatusTransitionError`` (an
        # ``OrderServiceError``, NOT a ``ValueError``) for an illegal
        # transition: uncaught, it was a 500 that rolled back the whole
        # batch (G0245). Mirrors ``mark_as_canceled``.

        for order in orders:
            try:
                with transaction.atomic():
                    # The order as it is now, not as the list read it.
                    locked = Order.objects.select_for_update().get(pk=order.pk)
                    refusal = why_not_sent(locked)
                    if refusal is None and question is not None:
                        refusal = bulk_question.untold(
                            request, locked, question
                        )
                    if refusal is None:
                        OrderLifecycleService.update_order_status(
                            order, target_status
                        )
                if refusal is not None:
                    self.message_user(
                        request,
                        _("Order %(order_id)s skipped: %(reason)s")
                        % {"order_id": order.id, "reason": refusal},
                        level="warning",
                    )
                    continue
                self.message_user(
                    request,
                    success_message % {"order_id": order.id},
                )
                if shipped_email_waits(order):
                    self.message_user(
                        request,
                        _(
                            "The customer of order %(order_id)s has not been "
                            "told yet: the email leaves when the order has a "
                            "courier and a tracking number that is not of a "
                            "canceled voucher. Fill them in on its page, "
                            "under “Shipping & Tracking”."
                        )
                        % {"order_id": order.id},
                        level="warning",
                    )
            except RefundOutstandingError as e:
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s skipped: refund its payment "
                        "first. %(amount)s paid for it has not gone back "
                        "yet, counting refunds still waiting for an answer."
                    )
                    % {"order_id": order.id, "amount": money(e.refundable)}
                    if e.refundable > 0
                    else _(
                        "Order %(order_id)s skipped: refund its payment first."
                    )
                    % {"order_id": order.id},
                    level="warning",
                )
            except InvalidStatusTransitionError as e:
                self.message_user(
                    request,
                    _("Order %(order_id)s skipped: %(reason)s")
                    % {"order_id": order.id, "reason": _why_not(e)},
                    level="warning",
                )

    @action(
        description=_("Cancel selected orders and restore stock"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
    )
    def mark_as_canceled(self, request, queryset):
        # No outer ``transaction.atomic`` here: ``OrderCancellation.cancel_order``
        # is already wrapped in its own atomic, and a batch-wide
        # rollback would undo successful cancels just because one
        # selected row is in a terminal state. Verified by prod admin
        # action on 2026-05-16 — selecting a mix of cancellable and
        # COMPLETED orders raised ``OrderCancellationError`` for the
        # COMPLETED row, bubbled up to a 500, and rolled back the
        # earlier successful cancel.
        answer = bulk_question.ask_first(
            self, request, queryset, bulk_question.CANCEL
        )
        if isinstance(answer, HttpResponse):
            return answer

        for order in answer:
            try:
                # A batch waits on a payment provider and a courier for each
                # order, so a later one can be paid meanwhile.
                canceled, refund_info = OrderCancellation.cancel_order(
                    order, customer_initiated=False, only_as_given=True
                )
                self.message_user(
                    request,
                    _("Order %(order_id)s marked as canceled")
                    % {"order_id": order.id},
                )
                courier_error = (
                    (canceled.metadata or {})
                    .get("cancellation", {})
                    .get("shipment_cancel", {})
                    .get("error")
                )
                if courier_error:
                    # Staff cancels go through whatever the courier says,
                    # so the parcel may still be delivered: say so here,
                    # not only in the order's metadata and history.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled but the courier "
                            "did not cancel its parcel (%(error)s); arrange "
                            "its return with the courier."
                        )
                        % {"order_id": order.id, "error": courier_error},
                        level="error",
                    )
                elif unanswered := (canceled.metadata or {}).get(
                    SHIPMENT_CANCEL_UNANSWERED_KEY
                ):
                    # The courier gave no answer: the sweep asks again
                    # by itself, but the parcel is live meanwhile and may
                    # be collected, so staff are told so now.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled, but the "
                            "courier gave no answer to the parcel cancel "
                            "(%(error)s). The parcel is still live and can "
                            "be picked up meanwhile: call the courier if it "
                            "must not ship. The cancel is also asked again "
                            "automatically every %(every)s minutes for up "
                            "to %(hours)s hours, and the order's history "
                            "says if it never answers."
                        )
                        % {
                            "order_id": order.id,
                            "error": unanswered.get("last_error", ""),
                            "every": (
                                settings.ORDER_SHIPMENT_CANCEL_SWEEP_EVERY_MINUTES
                            ),
                            "hours": settings.ORDER_SHIPMENT_CANCEL_RETRY_HOURS,
                        },
                        level="warning",
                    )
                elif SHIPMENT_CANCEL_PENDING_FLAG in (canceled.metadata or {}):
                    # The shipment is being worked on elsewhere (another
                    # cancel, a creation in flight), so the courier has
                    # not answered and nothing is recorded yet. Not an
                    # error: the sweep asks again by itself.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled. Its parcel "
                            "is already being worked on at the courier, "
                            "so the courier's answer to the cancel is not "
                            "recorded yet. The courier is asked again "
                            "automatically within %(minutes)s minutes, "
                            "and a refusal is noted in the order's "
                            "history."
                        )
                        % {
                            "order_id": order.id,
                            "minutes": shipment_cancel_wait_minutes(),
                        },
                    )
                if refund_info and refund_info.get("dispute_open"):
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled, but a dispute "
                            "is open on its payment, so the refund waits "
                            "until the dispute closes. Refund it then."
                        )
                        % {"order_id": order.id},
                        level="error",
                    )
                elif refund_info and not refund_info["refunded"]:
                    # The order is canceled and the money is still with
                    # the shop: say so, or "marked as canceled" reads as
                    # a finished job. The cause is in the order history.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled but its "
                            "payment was not refunded; see the order "
                            "history."
                        )
                        % {"order_id": order.id},
                        level="error",
                    )
            except OrderCancellationError as e:
                # Order not eligible (already shipped, delivered,
                # cancelled, etc.). Skip and report — not a server
                # error.
                self.message_user(
                    request,
                    _("Order %(order_id)s skipped: %(reason)s")
                    % {"order_id": order.id, "reason": e.reason},
                    level="warning",
                )
            except Exception as e:  # pragma: no cover — defensive
                logger.exception(
                    "Bulk cancel failed for order %s",
                    order.id,
                )
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s: unexpected error "
                        "(%(error)s) — check logs"
                    )
                    % {"order_id": order.id, "error": e.__class__.__name__},
                    level="error",
                )

    @action(
        description=_("Restock returned items"),
        icon="inventory_2",
        permissions=["restock"],
        dialog=ActionDialog(
            title=_("Restock returned items"),
            description=_(
                "Puts the units that came back on the shelf and records "
                "them on the order's lines, each in its own product (a "
                "variant is a product). Only units not put back yet can "
                'be entered. Pays nothing back: use "Return and refund" '
                "for the money, which can restock in the same step."
            ),
            form_class=RestockReturnedForm,
        ),
    )
    def restock_returned(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        if object_id is None:
            raise Http404
        statement = form.statement()
        return_refund.restock(
            self,
            request,
            object_id,
            form.quantities(),
            form.cleaned_data["reason"],
            withdrawal_id=statement.pk if statement is not None else None,
        )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    @staticmethod
    def _has_voucher_to_print(order: Order) -> bool:
        """Whether the order's carrier has issued a voucher."""
        adapter = ShippingService.adapter_for_order(order)
        shipment = adapter.shipment_for_order(order) if adapter else None
        return shipment is not None and adapter.has_label(shipment)

    @action(
        description=_("Download shipping voucher (PDF)"),
        permissions=["change"],
        icon="download",
    )
    def download_shipping_voucher(self, request, object_id):
        """Stream the carrier voucher PDF for the order's shipment.

        Provider-agnostic: routes through ``ShippingService`` so it
        works for BoxNow, ACS, and any future carrier that registers
        an adapter. Mirrors the same action on each carrier-specific
        ShipmentAdmin — admins triaging orders rarely click through
        to the shipment detail page, so duplicating the button here
        saves a hop. Falls back to a flash message + redirect when
        the order has no carrier attached or the carrier hasn't yet
        minted a voucher.
        """

        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return self._redirect_to_order_change(object_id)

        adapter = ShippingService.adapter_for_order(order)
        if adapter is None:
            messages.warning(
                request,
                _(
                    "Order #%(order_id)s has no shipping carrier "
                    "attached — nothing to download."
                )
                % {"order_id": order.id},
            )
            return self._redirect_to_order_change(object_id)

        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            messages.warning(
                request,
                _(
                    "No shipment row for order #%(order_id)s — the "
                    "create-shipment task has not run yet."
                )
                % {"order_id": order.id},
            )
            return self._redirect_to_order_change(object_id)

        # The carrier says whether it has booked the shipment
        # (``has_label``). Until it has, the shipment is still in a
        # pre-creation state (``pending_creation``, ``failed_creation``,
        # etc.), and once it is canceled its label is of no parcel: say so
        # instead of
        # showing the carrier's raw API error in the flash bar.
        if not adapter.has_label(shipment):
            labelled = adapter.shipment_state(shipment)
            state = labelled[1] if labelled else "pending"
            messages.warning(
                request,
                _(
                    "No voucher available for order #%(order_id)s — "
                    "the %(carrier)s shipment is in state "
                    "'%(state)s'."
                )
                % {
                    "order_id": order.id,
                    "carrier": adapter.code,
                    "state": state,
                },
            )
            return self._redirect_to_order_change(object_id)

        try:
            pdf_bytes = adapter.fetch_label_bytes(shipment, by_store_staff=True)
        except Exception:
            logger.exception(
                "Admin download_shipping_voucher failed for order %s",
                order.id,
            )
            messages.error(
                request,
                _(
                    "Failed to fetch %(carrier)s voucher for order"
                    " #%(order_id)s. The carrier API responded with"
                    " an error — see backend logs for the full"
                    " traceback."
                )
                % {"carrier": adapter.code, "order_id": order.id},
            )
            return self._redirect_to_order_change(object_id)

        identifier = getattr(shipment, "voucher_no", None) or getattr(
            shipment, "parcel_id", None
        )
        filename = f"{adapter.code}-voucher-{identifier}.pdf"
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = str(len(pdf_bytes))
        return response

    @action(
        description=_("Customer's orders"),
        permissions=["view"],
        icon="person_search",
        variant=ActionVariant.INFO,
    )
    def view_customer_orders_row(self, request, object_id):
        """Jump from a row to the changelist filtered by the same customer.

        Saves a click for support tickets where the agent is on order N
        and needs to see the customer's other orders. We use email as
        the join key because guest orders share email but not user_id.
        """
        try:
            order = Order.objects.only("id", "user_id", "email").get(
                pk=object_id
            )
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return redirect("admin:order_order_changelist")

        # Prefer linking by user FK when authenticated; fall back to
        # email for guest checkouts. `q=<email>` hits search_fields.
        customer = (
            {"user__id__exact": order.user_id}
            if order.user_id
            else {"q": order.email}
        )
        return redirect(
            urls.reverse("admin:order_order_changelist", query=customer)
        )
