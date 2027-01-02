"""Beat-driven order sweeps, fanned out per store."""

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from smtplib import SMTPException
from typing import Literal

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from django.utils import timezone
from requests import RequestException

from cart import checkout_reminder, consent_notice, reminder_switch
from core import celery_app
from core.db.locks import held_across_calls
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    TRANSIENT_DB_ERRORS,
    TRANSIENT_ERRORS,
    is_permanent_failure,
    is_recipient_refused,
    is_sending_credentials_refused,
)
from core.store_settings import store_setting
from emails.log import describe_failure
from emails.send import send_email, was_sent
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation_backfill import (
    backfill_credit_allocations,
)
from order.accounting.receipt_rules import clear_receipt_deferral
from order.communications.review_request import (
    awaiting_review_request,
    delivery_window,
)
from order.emails.customer import unreviewed_products
from order.enum.landed_payment import LandedPayment
from order.enum.status import OrderStatus
from order.exceptions import PaymentStatusUnavailableError
from order.inventory.reservations import StockReservations
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.confirmation import payment_went_through_q
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.shipment_cancel import (
    SHIPMENT_CANCEL_PENDING_FLAG,
    ShipmentCancellation,
    shipment_cancel_retry_until,
)
from order.models import (
    Order,
    PendingPaymentFee,
)
from order.payments import payment_hold, settlement
from order.payments.payment import get_payment_provider_class
from order.payments.provider import OpenPayment, PaymentProvider
from order.refunds import refund_reconciliation
from order.tasks.receipts import generate_order_invoice
from tenant.celery import dispatch_on_commit

logger = logging.getLogger(__name__)


@celery_app.task(
    name="order.tasks.cleanup_expired_stock_reservations",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def cleanup_expired_stock_reservations() -> int:
    """
    Cleanup expired stock reservations.

    This task should be run periodically (every 5 minutes) to release
    expired stock reservations and make the stock available again for
    other customers.

    Expired reservations are those where:
    - expires_at < current_time (past STOCK_RESERVATION_TTL_MINUTES)
    - consumed = False (not yet converted to sale or released)

    Returns:
        int: Number of expired reservations that were cleaned up
    """
    try:
        count = StockReservations.cleanup_expired_reservations()

        if count > 0:
            logger.info(
                f"Cleaned up {count} expired stock reservations",
                extra={"cleaned_count": count},
            )

        return count

    except Exception as e:
        logger.exception(
            "Error cleaning up expired stock reservations",
            extra={"error": str(e)},
        )
        return 0


@celery_app.task(
    name="order.tasks.complete_paid_delivered_orders",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def complete_paid_delivered_orders() -> dict[str, int]:
    """Advance every DELIVERED order that is paid to COMPLETED
    (``order.lifecycle.confirmation.payment_went_through_q``).

    ``OrderLifecycleService.maybe_advance_to_completed`` runs inline at exactly
    two moments — the carrier reporting DELIVERED and the COD reconcile
    flipping the payment — and nowhere else. Anything that pays a
    delivered order outside those two (staff entering a bank transfer or
    cash by hand in the admin, a payment webhook landing after the
    parcel) leaves it at DELIVERED for good, and so does an inline call
    that failed once. Prod 2026-09-20: orders 252 and 253 had their COD
    payout matched on 09-07 and were still DELIVERED; 73 and 92 were
    paid by hand and never moved.

    Idempotent and cheap (both statuses are indexed). Silent for the
    customer, like every automatic COMPLETED: the shopper already has the
    DELIVERED message and this is bookkeeping.

    Each order is read again as its turn comes, and ``maybe_advance_to_
    completed`` decides by the row under its lock.
    """
    candidate_ids = list(
        Order.objects.filter(
            payment_went_through_q(), status=OrderStatus.DELIVERED
        ).values_list("id", flat=True)
    )
    advanced = 0
    for order_id in candidate_ids:
        try:
            with transaction.atomic():
                order = Order.objects.get(pk=order_id)
                after = OrderLifecycleService.maybe_advance_to_completed(
                    order, silent_for_customer=True
                )
        except Exception:
            logger.exception(
                "complete_paid_delivered_orders: order %s could not be "
                "advanced",
                order_id,
            )
            continue
        if after.status == OrderStatus.COMPLETED:
            advanced += 1

    if candidate_ids:
        logger.info(
            "complete_paid_delivered_orders: candidates=%s advanced=%s",
            len(candidate_ids),
            advanced,
        )
    return {"candidates": len(candidate_ids), "advanced": advanced}


@celery_app.task(
    name="order.tasks.reconcile_pending_refunds",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def reconcile_pending_refunds() -> dict[str, int]:
    """Ask the payment provider what became of every refund attempt still
    PENDING after ``REFUND_RECONCILE_AFTER_MINUTES``.

    A provider call that ended without an answer leaves its attempt PENDING,
    holding its money until something resolves it
    (``order.refunds.refund_reconciliation``). A refund found at the provider is
    recorded, one the provider reports failed is declined, and one the
    lookup cannot decide (nothing found, several candidates, the provider
    unreadable) stays PENDING for staff: the dashboard counts it. Safe to
    repeat: an attempt is only ever resolved once, under the order lock.
    """
    counts = refund_reconciliation.reconcile_overdue()
    if any(counts.values()):
        logger.info("reconcile_pending_refunds: %s", counts)
    return counts


@celery_app.task(
    name="order.tasks.allocate_credit_sources",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def allocate_credit_sources() -> int:
    """Decide every refund, refund attempt and returned chargeback that owes
    a credit and has no allocation (``order.accounting.credit_allocation_backfill``),
    and ask again for the receipts that were waiting on them.

    The write paths decide an order's unallocated sources before they read
    or take room (``credit_allocation.allocate_order``); this decides what
    none of them has touched since: what a release that did not know about
    allocations booked, and a source that waited for a refund claim still
    PENDING to resolve (settled, declined, or recorded by staff, whichever
    path resolved it). When it decided sources of an order that has a
    receipt, the credit documents are requested. An order flagged
    ``receipt_deferred`` that has no undecided source left is issued its
    receipt now (``generate_order_invoice``). Idempotent; each order is
    handled under its lock. Returns how many sources it decided.
    """

    done = backfill_credit_allocations()
    if done:
        logger.info("allocate_credit_sources: allocated %s sources", done)
    for order in Order.objects.receipt_deferred():
        if order.invoice is not None:
            clear_receipt_deferral(order.pk)
        elif not credit_allocation.undecided(order):
            # The flag means "waiting for undecided sources", nothing more:
            # they are decided, so from here the receipt follows the normal
            # retries. A last failure leaves it on the missing receipts list.
            clear_receipt_deferral(order.pk)
            dispatch_on_commit(generate_order_invoice, [order.pk])
    return done


@celery_app.task(
    name="order.tasks.auto_cancel_stuck_pending_orders",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def auto_cancel_stuck_pending_orders() -> dict[str, int]:
    """Auto-cancel PENDING orders that will never be paid.

    Two buckets:
    - Orders of an online pay way, or of a deleted one, with FAILED payment
      older than ORDER_AUTO_CANCEL_FAILED_PAYMENT_MINUTES (default 30). An
      order that staff changed to cash or a transfer waits for that money
      (``order.lifecycle.pay_way_change``). A failed
      attempt leaves a Viva payment order payable until its expiry and a
      Stripe PaymentIntent open for another card, so the provider is asked
      to close the payment first, like the next bucket.
    - Orders of an online pay way with PENDING payment whose hold has ended:
      the payment link or session stopped being payable
      (``Order.payment_hold_expires_at``, ORDER_ONLINE_PAYMENT_HOLD_MINUTES) plus
      ORDER_ONLINE_PAYMENT_GRACE_MINUTES for a confirmation still on its
      way. The stock is released only when the payment can no longer
      succeed, so a late payment cannot book money for goods nobody
      reserved.

    Before cancelling either bucket, the provider is read: a payment it
    took whose webhook never landed is settled through the code that
    webhook runs (``order.payments.settlement``), so a charged order is
    never canceled unpaid, and a provider that cannot be read leaves the
    order for the next sweep. Then it is asked to close a payment that has
    no expiry of its own (a Stripe PaymentIntent). One the provider says is
    past the point of no return (processing) leaves the order open: its
    webhook settles it.

    Delegates to OrderCancellation.cancel_order which restores stock via
    StockManager.increment_stock and releases any outstanding
    StockReservation records.
    """
    now = timezone.now()

    # Every order is selected through ``payment_hold.swept_orders``, the
    # definition ``paymentDecidedBy`` is computed from, so the two cannot
    # drift. It leaves out an order a provider confirmed a charge for
    # that did not match its total (usually a shopper paying on a stale
    # checkout tab after the total moved): cancelling it here would close
    # a CHARGED order with refund_payment=False and email the customer
    # that it was cancelled. It needs a human.
    swept = payment_hold.swept_orders().values("pk")
    failed_qs = (
        payment_hold.expired_failed_payment_orders(now)
        .filter(pk__in=swept)
        .select_related("pay_way")
    )
    # Only auto-cancel online-payment orders — offline methods (COD,
    # bank transfer) are expected to sit PENDING until the customer
    # pays, sometimes for days (measured ACS lag ~4 days), so cancelling
    # them would kill live orders. Both querysets leave them out. An order
    # with no pay way at all (its row was deleted) is canceled only after a
    # failed payment: that one was online.
    pending_qs = (
        payment_hold.expired_unpaid_online_orders(now)
        .filter(pk__in=swept)
        .select_related("pay_way")
    )

    review_ids = list(
        payment_hold.payment_review_orders().values_list("id", flat=True)
    )
    if review_ids:
        logger.warning(
            "Skipping auto-cancel for %s order(s) with a confirmed charge "
            "that did not match the order total: %s",
            len(review_ids),
            review_ids,
        )

    canceled_failed = 0
    canceled_pending = 0
    skipped_open = 0
    settled = 0
    errors = 0

    def _payment_state(
        order,
    ) -> tuple[Literal["closed", "open", "settled"], Callable[[Order], bool]]:
        # Outside the row lock: these are provider round trips. An order
        # with no pay way (SET_NULL when it is deleted) or a pay way with
        # no registered provider has no online payment to close. A
        # provider that cannot be built (credentials removed) cannot be
        # read or close the payment either, but the payment may still land
        # (a Viva payment order stays payable until it expires), so it
        # waits for the stored hold like any payment that could not be
        # closed.
        #
        # What the order records as its payment is read before the provider
        # is, and the second value tells, under the row lock, whether the
        # order still records it: the cancel is decided on that payment. One
        # recorded meanwhile was never read, and an order that staff gave
        # another pay way meanwhile (the run reads its orders once, and can
        # take minutes) is no longer the sweep's to cancel.
        provider_class = (
            None
            if order.pay_way is None
            else get_payment_provider_class(order.pay_way.provider_code)
        )
        reads = provider_class or PaymentProvider
        observed = OpenPayment.of(order, reads)

        def still_as_read(locked) -> bool:
            return OpenPayment.of(locked, reads) == observed

        if provider_class is None:
            return "closed", still_as_read
        try:
            provider = provider_class()
        except ImproperlyConfigured:
            closed = payment_hold.hold_ended(order)
            return _closed_or_open(order, closed), still_as_read

        # The webhook that marks an order paid can be lost: what the
        # provider took is settled now, never canceled unpaid.
        try:
            landed = settlement.settle_landed_payment(order, provider.code)
        except PaymentStatusUnavailableError:
            logger.warning(
                "Auto-cancel skipped order %s: its provider could not "
                "be read, and a payment may have landed",
                order.id,
            )
            return "open", still_as_read
        if landed == LandedPayment.SETTLED:
            logger.warning(
                "Auto-cancel found money for order %s at its provider "
                "with no webhook: settled it, or put it to the store's "
                "review, instead",
                order.id,
            )
            return "settled", still_as_read
        if landed == LandedPayment.UNSETTLED:
            return "open", still_as_read
        closed = provider.close_payment(order)
        return _closed_or_open(order, closed), still_as_read

    def _closed_or_open(order, closed: bool) -> Literal["closed", "open"]:
        if not closed:
            logger.warning(
                "Auto-cancel skipped order %s: its payment may still land "
                "(the provider is processing it, or its hold is running)",
                order.id,
            )
        return "closed" if closed else "open"

    def _cancel_with_lock(order, reason, *still_due: Callable[[Order], bool]):
        # Re-fetch under row lock so concurrent beat workers can't both
        # cancel the same order. skip_locked means the losing worker
        # bails out cleanly instead of blocking.
        with transaction.atomic():
            locked = (
                Order.objects.select_for_update(skip_locked=True)
                .filter(pk=order.pk, status=OrderStatus.PENDING)
                .first()
            )
            if locked is None:
                return False
            if not all(holds(locked) for holds in still_due):
                logger.warning(
                    "Auto-cancel skipped order %s: its payment, its pay way "
                    "or its time to pay changed after they were read",
                    order.id,
                )
                return False
            OrderCancellation.cancel_order(
                locked,
                reason=reason,
                refund_payment=False,
                customer_initiated=False,
            )
            return True

    for order in failed_qs.iterator():
        try:
            # A failed attempt leaves a Stripe PaymentIntent open for
            # another card: it is closed like a stale one, or the shopper
            # could still pay an order whose stock was released.
            state, still_as_read = _payment_state(order)
            if state == "settled":
                settled += 1
                continue
            if state == "open":
                skipped_open += 1
                continue
            if _cancel_with_lock(
                order,
                "Auto-canceled: payment failed and not retried",
                still_as_read,
            ):
                canceled_failed += 1
        except Exception:
            errors += 1
            logger.exception(
                "Auto-cancel (failed-payment) error for order %s",
                order.id,
            )

    for order in pending_qs.iterator():
        try:
            state, still_as_read = _payment_state(order)
            if state == "settled":
                settled += 1
                continue
            if state == "open":
                skipped_open += 1
                continue
            if _cancel_with_lock(
                order,
                "Auto-canceled: payment never completed",
                still_as_read,
                # Staff who changed the pay way and back left the payment as
                # it was read, with a new time to pay.
                payment_hold.hold_ended,
            ):
                canceled_pending += 1
        except Exception:
            errors += 1
            logger.exception(
                "Auto-cancel (stale-pending) error for order %s",
                order.id,
            )

    total = canceled_failed + canceled_pending
    if total or errors:
        logger.info(
            "auto_cancel_stuck_pending_orders: canceled_failed=%s canceled_pending=%s errors=%s",
            canceled_failed,
            canceled_pending,
            errors,
        )

    # What is still held after the sweep: a pile-up of orders nobody is
    # paying for locks stock other shoppers cannot buy.
    alert_threshold = int(store_setting(payment_hold.ALERT_SETTING))
    if alert_threshold > 0:
        unpaid = Order.objects.holding_stock_for_online_payment().count()
        if unpaid >= alert_threshold:
            logger.warning(
                payment_hold.SPIKE_MESSAGE,
                extra={
                    "fields": {
                        "unpaid_online_orders": unpaid,
                        "threshold": alert_threshold,
                    }
                },
            )
    return {
        "canceled_failed": canceled_failed,
        "canceled_pending": canceled_pending,
        "skipped_open": skipped_open,
        "settled": settled,
        "errors": errors,
    }


@celery_app.task(
    name="order.tasks.finish_pending_shipment_cancels",
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def finish_pending_shipment_cancels(
    *, max_per_run: int = 100
) -> dict[str, int]:
    """Ask the courier to cancel the shipment of every canceled order
    that never got that far (#713).

    A staff or system cancel commits first and asks the courier
    afterwards, with no row locked (``OrderCancellation.cancel_order``). A
    worker that stops between the two leaves the order CANCELED, and
    refunded, with a voucher the courier still holds. The cancel marks
    the order in its own transaction
    (``SHIPMENT_CANCEL_PENDING_FLAG``), so that state is found here and
    finished by the same ``cancel_attached_shipment``, which records the
    courier's answer and removes the flag.

    Only a cancel older than
    ``ORDER_SHIPMENT_CANCEL_SWEEP_AFTER_SECONDS`` is taken: a younger one
    may still be waiting for its courier. Safe to run beside it all the
    same, and beside another run of itself, so it takes no lock of its
    own: a cancel the other one has in flight refuses this one as
    already running (``CarrierBusyError``), which is not an answer and
    leaves the flag; both carriers' cancel is a no-op on a shipment
    already canceled; and the first answer recorded is the one kept.
    The same holds for a creation in flight or still settling: the order
    stays flagged and is asked about on a later run.

    It also asks again for a courier that gave no answer
    (``CarrierUnavailableError``), on every run until
    ``ORDER_SHIPMENT_CANCEL_RETRY_HOURS`` after the cancel, when
    ``cancel_attached_shipment`` records the last failure for staff.
    A courier that gives no answer in a run is not asked about its other
    orders in that run: during an outage each would wait out the same
    timeout and keep the run, and the worker, busy for nothing. An order
    whose retries are over is still asked once, so it gets its answer;
    "over" is read when the order comes up, since the courier calls
    before it take time.

    *max_per_run* bounds the couriers asked in one run, not the orders
    looked at: the orders a silent courier holds are passed over without a
    call, so however many it holds they never keep another courier's
    pending cancels from being asked. The candidates are read as ids and
    times only, oldest first, and each order asked is loaded then, fresh.

    Beat-scheduled through
    ``tenant.tasks.fanout_finish_pending_shipment_cancels``.
    """
    cutoff = timezone.now() - timedelta(
        seconds=settings.ORDER_SHIPMENT_CANCEL_SWEEP_AFTER_SECONDS
    )
    pending = (
        Order.objects.filter(
            status=OrderStatus.CANCELED,
            metadata__has_key=SHIPMENT_CANCEL_PENDING_FLAG,
            status_updated_at__lt=cutoff,
        )
        .order_by("status_updated_at")
        .values_list("pk", "shipping_provider_id", "status_updated_at")
    )

    finished = still_pending = asked = 0
    silent_couriers: set[int] = set()
    for pk, provider_id, canceled_at in pending:
        if asked >= max_per_run or (
            provider_id in silent_couriers
            and timezone.now() < shipment_cancel_retry_until(canceled_at)
        ):
            still_pending += 1
            continue
        order = Order.objects.filter(
            pk=pk, metadata__has_key=SHIPMENT_CANCEL_PENDING_FLAG
        ).first()
        if order is None:
            # Answered meanwhile, by the first attempt or another run.
            continue
        asked += 1
        logger.warning(
            "Order %s was canceled at %s and holds no answer from its "
            "courier to the shipment cancel: asking now",
            order.id,
            order.status_updated_at,
        )
        cancellation = (order.metadata or {}).get("cancellation") or {}
        unanswered = ShipmentCancellation.cancel_attached_shipment(
            order, cancellation.get("reason", "")
        )
        if unanswered and order.shipping_provider_id is not None:
            silent_couriers.add(order.shipping_provider_id)
        # ``order`` carries the metadata as written: the flag is gone
        # once an answer is recorded, and stays for a shipment that is
        # being worked on elsewhere.
        if SHIPMENT_CANCEL_PENDING_FLAG in (order.metadata or {}):
            still_pending += 1
        else:
            finished += 1
    return {"finished": finished, "still_pending": still_pending}


def _log_refused_credentials(what: str, error: Exception) -> None:
    """The one line of a run that ends because the store's own credentials are
    refused: every other email of it would fail the same way, and a login
    repeated with a wrong password can lock the mail account."""
    logger.error(
        "%s: the run ends, the store's mail credentials are refused: %s",
        what,
        describe_failure(error),
    )


def _log_cart_mail_failure(what: str, cart_id: int, error: Exception) -> None:
    """A relay's refusal quotes the address, and ``send_email`` has logged it
    without: a traceback only for our own failure."""
    logger.error(
        "%s for cart %s failed: %s",
        what,
        cart_id,
        describe_failure(error),
        exc_info=not isinstance(error, (SMTPException, RequestException)),
    )


def _tell_guests_of_their_consent(hours: Sequence[int], now: datetime) -> int:
    """Send the emails of ``cart.consent_notice`` due now; how many left. One
    cart's failure never keeps the email from the next: the next hourly run is
    its next attempt. The task's time limit and refused credentials are no
    cart's failure and end the run."""
    told = 0
    for cart_id in consent_notice.carts_to_tell(hours, now):
        try:
            told += consent_notice.tell_guest(cart_id, hours, now)
        except SoftTimeLimitExceeded:
            raise
        except Exception as error:
            if is_sending_credentials_refused(error):
                _log_refused_credentials("Consent notices", error)
                break
            _log_cart_mail_failure("Consent notice", cart_id, error)
    if told:
        logger.info("Told %s guests of their consent to reminders", told)
    return told


@celery_app.task(
    name="order.tasks.send_checkout_abandonment_emails",
    base=MonitoredTask,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def send_checkout_abandonment_emails() -> int:
    """Send the checkout reminders due now, then the emails that tell guests
    of the consent a reminder needs (:func:`_tell_guests_of_their_consent`);
    returns how many emails went out.

    The reminders go first because their time runs out, while an email about a
    consent only leaves an hour later: however many of those are slow, a run
    that ends at its time limit has reached the reminders. None of them makes a
    reminder of the same run due.
    """
    hours = reminder_switch.reminder_hours()
    if not hours:
        return 0
    now = timezone.now()
    sent, goes_on = _send_due_reminders(hours, now)
    if goes_on:
        sent += _tell_guests_of_their_consent(hours, now)
    return sent


def _send_due_reminders(
    hours: Sequence[int], now: datetime
) -> tuple[int, bool]:
    """Send the reminders due now; how many left, and whether the run goes on:
    not once the store's own credentials are refused.

    ``cart.checkout_reminder`` decides which cart is due which of the
    store's ``CHECKOUT_ABANDONMENT_REMINDER_HOURS`` steps and spends the step
    before the email is sent. A step stays spent whether the email left or
    was skipped (an opt-out, the reminder switched off): it must not go out
    late the day that changes. A failure gives it back, and the next hourly run
    is the next attempt, under the same delivery ``ref``. Only a refusal of the
    address itself spends it, and a guest's address goes: a store whose own
    credentials or sender are refused says nothing about its shoppers. One
    cart's failure never keeps the reminder from the next. The task's time limit
    is no cart's failure: it gives the step back and ends the run, before the
    worker is killed with the step spent.
    """
    sent = 0
    goes_on = True
    for cart_id in checkout_reminder.carts_to_check(hours, now):
        due = None
        try:
            due = checkout_reminder.claim_due_reminder(cart_id, hours, now)
            if due is None:
                continue
            went_out = due.stands() and was_sent(
                send_email(
                    reminder_switch.REMINDER_EMAIL,
                    due.cart,
                    recipient=due.recipient,
                    ref=due.delivery_ref,
                )
            )
        except SoftTimeLimitExceeded:
            if due is not None:
                due.give_back()
            raise
        except Exception as error:
            if due is not None and is_sending_credentials_refused(error):
                due.give_back()
                _log_refused_credentials("Checkout reminders", error)
                goes_on = False
                break
            _log_cart_mail_failure("Checkout reminder", cart_id, error)
            if due is None:
                continue
            if not is_recipient_refused(error):
                due.give_back()
                continue
            went_out = False
        due.settle(went_out=went_out)
        sent += went_out
    if sent:
        logger.info("Sent %s checkout-abandonment emails", sent)
    return sent, goes_on


@celery_app.task(
    name="order.tasks.send_review_request_emails",
    base=MonitoredTask,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def send_review_request_emails() -> dict[str, int]:
    """Remind customers to review an order, once, a few days after delivery.

    Which orders is
    ``order.communications.review_request.awaiting_review_request`` (the
    store's ``REVIEW_REQUEST_DELAY_DAYS``; 0 is off). Each order is read,
    mailed and stamped (``Order.review_request_sent_at``) under an advisory
    lock on it (``core.db.locks.held_across_calls``), so two overlapping runs
    cannot both mail it: the one that waits finds it stamped. The stamp is
    set only after the order is settled: mailed, skipped (nothing left to
    review, the customer opted out, the store switched the email off) or
    failed in a way another attempt cannot fix. A transient failure leaves it
    unstamped, and the next daily run is the retry for as long as the order
    stays in the catch-up window. So does a refusal of the store's own
    credentials, which ends the run. A stamp set BEFORE the mail would
    lose it with a worker that is cancelled or killed mid-send (a lost
    broker connection, the pod's grace period ending); the lock goes with
    that worker's session instead, and the redelivered run mails the order.
    Delivery is at-least-once: a worker killed after the mail left and
    before the stamp mails it again (under the same delivery id).
    """
    window = delivery_window()
    if window is None:
        return {"sent": 0, "skipped": 0, "failed": 0}
    sent = skipped = failed = 0
    for order in awaiting_review_request(window).select_related("user"):
        with held_across_calls(
            f"order.review_request:{connection.schema_name}:{order.pk}"
        ):
            if not Order.objects.filter(
                pk=order.pk, review_request_sent_at__isnull=True
            ).exists():
                continue
            try:
                if not unreviewed_products(order):
                    skipped += 1
                elif was_sent(send_email("order.review_request", order)):
                    sent += 1
                else:
                    skipped += 1
            except Exception as error:
                failed += 1
                if is_sending_credentials_refused(error):
                    _log_refused_credentials("Review requests", error)
                    break
                logger.exception(
                    "Review request for order #%s failed", order.id
                )
                if not is_permanent_failure(error):
                    continue
            Order.objects.filter(pk=order.pk).update(
                review_request_sent_at=timezone.now()
            )
    if sent or failed:
        logger.info(
            "Review requests: sent=%s skipped=%s failed=%s",
            sent,
            skipped,
            failed,
        )
    return {"sent": sent, "skipped": skipped, "failed": failed}


@celery_app.task(
    name="order.tasks.purge_expired_pending_payment_fees",
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_expired_pending_payment_fees() -> dict[str, int]:
    """Delete fees older than ``PENDING_PAYMENT_FEE_RETENTION_DAYS`` whose
    payment was never booked.

    A fee is deleted as soon as its payment is recorded, so only the fee of
    a payment that never settled reaches this sweep. Runs per tenant through
    ``tenant.tasks.fanout_purge_expired_pending_payment_fees``.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.PENDING_PAYMENT_FEE_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        PendingPaymentFee.objects.filter(created_at__lt=cutoff)
    )
    if deleted:
        logger.info("Purged %s pending payment fees", deleted)
    return {"deleted": deleted}
