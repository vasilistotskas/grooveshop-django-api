"""Canceling an order: stock back, status CANCELED, the payment refunded.

``OrderCancellation.cancel_order`` is the one way an order is canceled. The
order's own part is one transaction under its row lock; the courier is asked
outside it (``order.lifecycle.shipment_cancel``), and the refund follows its
commit (``order.refunds.service.RefundService``).
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from order.accounting.receipt_rules import hold_receipt_for_cancel
from order.enum.status import (
    OrderStatus,
)
from order.exceptions import (
    DisputeOpenError,
    OrderCancellationError,
    OrderMovedError,
    OrderNotCancelableError,
    PaymentError,
    StockReservationError,
)
from order.inventory.reservations import StockReservations
from order.inventory.stock import StockManager
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.shipment_cancel import (
    SHIPMENT_ALREADY_CANCELED,
    SHIPMENT_CANCEL_PENDING_FLAG,
    ShipmentCancellation,
)
from order.models.history import OrderHistory
from order.models.order import (
    Order,
)
from order.models.stock_reservation import StockReservation
from order.payments.payment_ledger import PaymentLedger
from order.refunds.service import RefundService

logger = logging.getLogger(__name__)


class OrderCancellation:
    @classmethod
    def cancel_order(
        cls,
        order: Order,
        reason: str = "",
        refund_payment: bool = True,
        canceled_by: int | None = None,
        *,
        customer_initiated: bool = True,
        shipment_already_canceled: bool = False,
        only_as_given: bool = False,
    ) -> tuple[Order, dict[str, Any] | None]:
        """Cancel an order: stock back, status CANCELED, voucher, refund.

        ``shipment_already_canceled`` is for a cancel that follows the
        shipment's own (:meth:`cancel_for_dead_shipment`): the courier is
        not asked at all, before or after, and the order records
        :data:`SHIPMENT_ALREADY_CANCELED`.

        ``only_as_given`` is for a cancel somebody agreed to after being told
        what it does to *order* as it is given here: one whose status or
        payment has moved by the time its row is locked raises
        :class:`OrderMovedError` and nothing changes.

        ``customer_initiated`` is the caller's call, taken from what it
        already knows (the cancel endpoint: the requester is not store
        staff). A customer cancel asks the courier to cancel the voucher
        FIRST and only goes on when the courier confirms or the order has
        no voucher. A courier that refuses (voucher already on a pickup
        list, parcel already at a locker) raises
        :class:`ParcelWithCourierError`, one that gives no answer raises
        :class:`CourierUnreachableError`, and either way nothing changes —
        no status, no refund, no shipment. That ask is a carrier HTTP
        call, so a customer cancel must not run inside an open
        transaction.

        Staff and system callers pass ``customer_initiated=False``: they
        cancel and refund regardless, the courier is asked afterwards on
        a best-effort basis, and a refusal is recorded in
        ``metadata['cancellation']['shipment_cancel']`` and in a staff
        history note. The default is the strict one, so a caller that
        forgets to choose is held to the courier's answer.

        That later ask runs once the cancel has COMMITTED
        (:meth:`ShipmentCancellation.cancel_attached_shipment`), so no order, product or
        shipment row is locked while the courier answers. A caller that
        holds no transaction reads the answer on the order it gets back.
        One that cancels inside its own transaction (the auto-cancel
        sweep, under its row lock) gets the order back before the
        courier is asked: the ask follows that transaction's commit.
        """
        customer_asked_courier = (
            customer_initiated and not shipment_already_canceled
        )
        if shipment_already_canceled:
            shipment_cancel = dict(SHIPMENT_ALREADY_CANCELED)
        elif customer_asked_courier:
            shipment_cancel = ShipmentCancellation._ask_courier_to_cancel(
                order, reason
            )
        else:
            shipment_cancel = None
        try:
            canceled = cls._cancel_order_locked(
                order,
                reason,
                canceled_by,
                shipment_cancel=shipment_cancel,
                only_as_given=only_as_given,
            )
        except Exception:
            # The note is for a cancel that asked the courier, got the
            # voucher canceled and then failed: staff must issue a new
            # one. A shipment that was dead before this ran has no such
            # story to tell.
            if (
                customer_asked_courier
                and shipment_cancel is not None
                and shipment_cancel["dispatched"]
            ):
                ShipmentCancellation._note_shipment_canceled_without_order(
                    order
                )
            raise
        if shipment_cancel is None:
            # ``on_commit`` runs this at once when no transaction is open
            # (every caller but the auto-cancel sweep), and after the
            # caller's own commit otherwise: either way the courier is
            # never asked while a row lock is held.
            transaction.on_commit(
                lambda: ShipmentCancellation.cancel_attached_shipment(
                    canceled, reason
                )
            )
        # The cancel is committed; the refund is its own claim, call and
        # record (``refund_order``), so no transaction is open while the
        # provider answers.
        return canceled, cls._refund_canceled_order(
            canceled, reason, refund_payment
        )

    @staticmethod
    def refunds_on_cancel(order: Order) -> bool:
        """Whether canceling *order* asks for its payment back: it was paid
        by a payment that has an id. The refund itself can still be refused
        (an open dispute, cash the merchant has to give back themselves)."""
        return bool(
            order.payment_id
            and order.pay_way
            and (order.is_paid or PaymentLedger.refundable(order) > 0)
        )

    @classmethod
    def _refund_canceled_order(
        cls, order: Order, reason: str, refund_payment: bool
    ) -> dict[str, Any] | None:
        """Refund what a canceled order still holds: everything for a paid
        order, the rest for one a provider's dashboard already refunded in
        part. ``None`` when nothing is to be refunded."""
        if not (refund_payment and cls.refunds_on_cancel(order)):
            return None
        try:
            result = RefundService.refund_order(
                order=order,
                amount=None,
                reason=f"Order canceled: {reason}"
                if reason
                else "Order canceled",
            )
        except PaymentError as exc:
            # Refused before any provider was asked (a dispute is open,
            # nothing is left to refund, no credentials): the reason is
            # staff-readable, so it goes where staff look.

            logger.warning(
                "Refund for canceled order %s not made: %s", order.id, exc
            )
            OrderHistory.log_note(
                order=order,
                note=(
                    "The canceled order was not refunded: "
                    f"{exc}"
                    + (
                        " The refund waits until the dispute closes; "
                        "refund the order then."
                        if isinstance(exc, DisputeOpenError)
                        else ""
                    )
                ),
            )
            return {
                "refunded": False,
                "error": str(_("The refund could not be processed.")),
                "message": "Order canceled but refund failed",
                "dispute_open": isinstance(exc, DisputeOpenError),
            }
        except Exception:
            logger.exception(
                "Error processing refund for canceled order %s", order.id
            )
            return {
                "refunded": False,
                "error": str(_("The refund could not be processed.")),
                "message": "Order canceled but refund failed",
            }
        if result.complete:
            return {
                "refunded": True,
                "refund_id": (
                    result.refund_ids[-1] if result.refund_ids else None
                ),
                "message": "Payment refunded successfully",
            }
        # ``declined["error"]`` carries raw provider exception text (see
        # src/order/payments/payment.py) — log it, never return it (CodeQL
        # py/stack-trace-exposure).
        logger.error(
            "Refund failed for canceled order %s: %s",
            order.id,
            (result.declined or {}).get("error"),
        )
        return {
            "refunded": False,
            "error": str(_("The refund could not be processed.")),
            # A refund split across payments can be declined part-way: say
            # so, the shares made are in the order's history.
            "message": (
                "Order canceled but only part of the payment was refunded"
                if result.paid_something
                else "Order canceled but refund failed"
            ),
        }

    @classmethod
    @transaction.atomic
    def _cancel_order_locked(
        cls,
        order: Order,
        reason: str,
        canceled_by: int | None,
        *,
        shipment_cancel: dict[str, Any] | None,
        only_as_given: bool,
    ) -> Order:
        given = (order.status, order.payment_status)
        # Lock the order row to prevent concurrent cancellation requests
        # from both restoring stock
        order = Order.objects.select_for_update().get(id=order.id)
        if only_as_given and given != (order.status, order.payment_status):
            raise OrderMovedError(
                order_id=order.id,
                reason=str(_("It changed while you were being asked.")),
            )

        if not order.can_be_canceled:
            error_message = _(
                "Order in status {status} cannot be canceled. "
                "Only orders in PENDING or PROCESSING status can be canceled."
            ).format(status=order.status)
            logger.warning(
                "Cannot cancel order %s: %s", order.id, error_message
            )
            raise OrderNotCancelableError(
                order_id=order.id, reason=error_message
            )

        try:
            reservation_ids = (
                order.metadata.get("stock_reservation_ids", [])
                if order.metadata
                else []
            )
            # What the order is actually HOLDING — see the restore loop
            # below for why that is not the quantities it lists.
            outstanding = StockManager.units_held_by([order.id])
            # Every product this cancel touches (each reservation release
            # and each restore takes a product lock, and they run in the
            # order the order's own rows happen to come back) is locked
            # up front in pk order, so a cancel cannot deadlock with a
            # checkout or another cancel that shares a product.
            StockManager.lock_products(
                set(outstanding)
                | set(
                    StockReservation.objects.filter(
                        id__in=reservation_ids
                    ).values_list("product_id", flat=True)
                )
            )

            # Release stock reservations if they exist
            for reservation_id in reservation_ids:
                try:
                    StockReservations.release_reservation(reservation_id)
                    logger.info(
                        "Released reservation %s for canceled order %s",
                        reservation_id,
                        order.id,
                    )
                except StockReservationError as e:
                    # The periodic cleanup task runs every 5 min and
                    # flips expired reservations to consumed=True. On
                    # stale cancels (e.g. auto_cancel_stuck_pending_orders
                    # on 24h-old PENDING orders) this is the normal
                    # happy path, not an error — log at DEBUG.
                    if "already consumed" in str(e):
                        logger.debug(
                            "Reservation %s already consumed for order %s (expected for stale cancels)",
                            reservation_id,
                            order.id,
                        )
                    else:
                        logger.warning(
                            "Failed to release reservation %s: %s",
                            reservation_id,
                            e,
                        )
                except Exception as e:
                    logger.warning(
                        "Failed to release reservation %s: %s",
                        reservation_id,
                        e,
                    )
                    # Continue with other reservations even if one fails

            # Restore the stock this order is actually HOLDING, which is
            # not the same as the quantities it lists. Only two operations
            # move physical stock — decrement_stock and
            # convert_reservation_to_sale, both logged as DECREMENT against
            # the order — while an OrderItem created any other way (the
            # standalone OrderItem admin, a repair script) never decremented
            # anything: handle_order_item_post_save deliberately skips it to
            # avoid double-counting the checkout path. Restoring per listed
            # item therefore invented stock that never left the shelf.
            #
            # Summing the order's own physical movements gets every case
            # right: nothing taken restores nothing, a partially restored
            # order restores only the remainder, and cancelling twice is a
            # no-op because the first restore's INCREMENT rows net it out.
            # RESERVE/RELEASE rows are excluded — a reservation is a logical
            # hold and leaves physical stock untouched (stock_before ==
            # stock_after).
            for product_id, quantity in outstanding.items():
                if not quantity:
                    continue
                try:
                    StockManager.increment_stock(
                        product_id=product_id,
                        quantity=quantity,
                        order_id=order.id,
                        # ``reason`` defaults to "", and the bare f-string
                        # left "Order 270 canceled:" in the stock log —
                        # a dangling colon that reads as a truncated
                        # message when you are chasing a stock movement.
                        # Same shape the refund call below already uses.
                        reason=(
                            f"Order {order.id} canceled: {reason}"
                            if reason
                            else f"Order {order.id} canceled"
                        ),
                    )
                    logger.info(
                        "Restored stock for product %s: +%s (order %s canceled)",
                        product_id,
                        quantity,
                        order.id,
                    )
                except Exception:
                    logger.exception(
                        "Failed to restore stock for product %s",
                        product_id,
                    )
                    # Continue with other products even if one fails

            old_status = order.status
            order.status = OrderStatus.CANCELED
            order.status_updated_at = timezone.now()
            # ``Order.save()`` settles an unpaid ``payment_status`` on this
            # transition (CANCELED, and the refund below moves a paid one
            # to REFUNDED); it adds the column to ``update_fields`` itself.

            if not order.metadata:
                order.metadata = {}

            order.metadata["cancellation"] = {
                "reason": reason,
                "canceled_at": timezone.now().isoformat(),
                "canceled_by": canceled_by,
                "previous_status": old_status,
            }
            if shipment_cancel is not None:
                # The courier already confirmed (a customer cancel asks it
                # first), or the shipment was canceled before the order:
                # the courier is not asked again.
                order.metadata["cancellation"]["shipment_cancel"] = (
                    shipment_cancel
                )
            else:
                # The courier is asked once this transaction has
                # committed. The flag is the durable half of that: it
                # commits with the cancel and goes with the answer.
                order.metadata[SHIPMENT_CANCEL_PENDING_FLAG] = True

            # An order never confirmed was never announced (a card order
            # nobody paid): its customer was told nothing about it, so its
            # cancel is not announced either, whoever cancels it. The
            # stock, the reservations and the payment are settled as for
            # any cancel.
            if order.confirmed_at is None:
                OrderLifecycleService.suppress_customer_status_notifications(
                    order, OrderStatus.CANCELED.value
                )

            # A courier order's receipt not yet handed to the customer is
            # set aside to be canceled in myDATA, here, under this lock and
            # before the save: credits are created under the lock, and the
            # save is what asks for them (``request_credit_documents``), so
            # none can be created between the cancel and the hold; the
            # receipt's email reads the hold before it sends.
            # ``order_canceled``, sent after the commit, settles it
            # (``settle_canceled_receipt``).
            hold_receipt_for_cancel(order)
            order.save(
                update_fields=["status", "status_updated_at", "metadata"]
            )

            # order_canceled signal is dispatched by
            # handle_order_status_changed via the post_save chain.
            # Do not send it manually here to avoid double-firing.

            logger.info(
                "Order %s canceled successfully (previous status: %s)",
                order.id,
                old_status,
            )

            # No courier call here: this transaction holds the order's
            # row lock and the locks of the products it restocked.
            # ``cancel_order`` asks the courier after the commit.
            return order

        except Exception as e:
            logger.exception("Error canceling order %s", order.id)
            raise OrderCancellationError(
                order_id=order.id,
                reason=_("Failed to cancel order: {error}").format(
                    error=str(e)
                ),
            ) from e

    @classmethod
    def cancel_for_dead_shipment(
        cls, order: Order, *, carrier: str, silent_for_customer: bool
    ) -> None:
        """Cancel an order whose shipment was canceled before it left.

        A carrier sync that finds the shipment CANCELED (ACS: the admin
        retire action or a voucher cancel; a BoxNow ``canceled`` parcel
        leaves its order open, ``order.lifecycle.follow_up``) is looking at a
        parcel that never shipped. Such an order
        is not "status CANCELED", it is a cancellation: stock goes back
        on the shelf, the reservation is released, the payment settled,
        the history and signals fired — everything :meth:`cancel_order`
        owns. A bare status write flipped the label and stranded the
        stock (prod order 248, retired 2026-09-13, still PROCESSING a
        week later with its unit still counted as sold).

        The refund is left to a human: nobody asked for this cancel, and
        on a replay the event is historic — moving money without someone
        looking is worse than one WARNING.

        The courier is not asked to cancel: the shipment already is, and
        the caller is a tracking sync holding the shipment's row lock, so
        a call to the courier here would run inside its transaction.

        Raises ``OrderNotCancelableError`` when the order's status no
        longer allows a cancel, and ``OrderCancellationError`` when the
        cancel failed on the way and is worth another attempt.
        """
        if silent_for_customer:
            OrderLifecycleService.suppress_customer_status_notifications(
                order, OrderStatus.CANCELED.value
            )
        if order.is_paid:
            logger.warning(
                "%s shipment canceled for a PAID order=%s — canceling "
                "without a refund; refund it by hand.",
                carrier,
                order.id,
            )
        cls.cancel_order(
            order,
            reason=f"{carrier} shipment canceled before dispatch",
            refund_payment=False,
            customer_initiated=False,
            shipment_already_canceled=True,
        )
