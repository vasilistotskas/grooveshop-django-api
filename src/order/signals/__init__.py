from django.dispatch import Signal

order_created = Signal()
# Sent once per order, by ``OrderLifecycleService.confirm``, when the order
# is confirmed: at creation, or when its online payment settles.
order_confirmed = Signal()
order_status_changed = Signal()
order_paid = Signal()
order_canceled = Signal()
order_shipped = Signal()
order_delivered = Signal()
order_completed = Signal()
# Dispatched once per REFUND row recorded on the payment ledger
# (``LedgerEntries.record_refund``), after ``order.payment_status`` was
# derived from it. Keyword arguments:
#
# * ``amount`` (``Money``, always present): what THIS refund paid back.
#   Receivers that use it declare it as a required argument, so a sender
#   that leaves it out fails loudly instead of being read as "everything".
# * ``reason`` (``str``, optional).
#
# ``order.payment_status`` says how much of the order is back:
# PARTIALLY_REFUNDED while part of the payment, or of what the order paid
# with gift cards and points, remains to return, REFUNDED once nothing does
# (``PaymentLedger.refund_status``). The points the order earned are
# reversed once, on REFUNDED; the gift cards and spent points go back only
# as the value of a refund beyond the provider's money
# (``order_stored_value_returned``), never because this signal fired.
order_refunded = Signal()
# Dispatched once per refund share that went back onto gift cards and
# loyalty points (``RefundPayout._return_stored_value``): value returned
# without a provider moving money, so there is no ledger row and no
# ``order_refunded``. Keyword arguments: ``amount`` (``Money``, the value
# of the share), ``gift_card`` (``Money`` credited to cards), ``points``
# (int restored), ``reason`` and ``previous_payment_status``. The order's
# ``payment_status`` is already derived, so REFUNDED here means the whole
# of a paid order is back: the receivers that follow a completed refund (the
# retail settlement document, the reversal of the points it earned) act then.
# An order whose money was never collected stays PENDING or CANCELED
# (``PaymentLedger.refund_status``), and its settlement document follows the
# move to CANCELED.
order_stored_value_returned = Signal()
# Dispatched once per REFUND_REVERSAL row recorded on the payment ledger
# (``RefundBooking.book_refund_reversal``): the provider reported that a refund
# the ledger counted failed, so the money is held again. Keyword argument:
# ``order``, whose ``payment_status`` is already derived. What was given back on
# the strength of the refund stays given (``order.webhooks.stripe.refunds``).
order_refund_reversed = Signal()
# Dispatched once per CHARGEBACK row recorded on the payment ledger
# (``LedgerEntries.record_chargeback``): a lost dispute took ``amount``
# (``Money``) back. Deliberately not ``order_refunded``: nothing was paid
# back to the customer, so no refund email, Meta event or gift-card
# release follows. ``chargeback`` is the ledger row.
order_charged_back = Signal()
# Dispatched when a poll of the provider put a Stripe payment through
# ``PaymentSettlementService.handle_payment_succeeded``
# (``PaymentPollService.get_payment_status``), with what that returned.
# Keyword arguments: ``outcome`` (the ``PaymentEventOutcome``, or ``None``
# when no order holds the intent) and ``payment_intent_id``. The receiver
# announces it as the webhook announces its own (``announce_stripe_payment_applied``).
# A signal and not a call, because the receivers import the service.
order_stripe_payment_polled = Signal()
# Dispatched when a succeeded Stripe intent of the store's own has no order
# (``PaymentReviewService.report_payment_without_order``). Keyword
# arguments: ``payment_id`` and ``captured`` (``Money``). The receiver queues
# the alert. A signal and not a call, because the order services import no task.
payment_without_order_found = Signal()
# Dispatched when a charge was booked on a CANCELED order
# (``PaymentReviewService.record_payment_after_cancel``), inside the
# settlement's transaction. Keyword arguments: ``order_id``, ``payment_id``
# and ``payment_method``. The receiver queues the staff alert after the
# commit. A signal and not a call, because the order services import no task.
payment_after_cancel_recorded = Signal()
# Dispatched when the sale of an order that had been undone (it closed unpaid,
# or all that was paid for it went back) was put back, because its customer
# kept the goods and paid in cash
# (``order.lifecycle.kept_goods``), inside that transaction. Keyword argument:
# ``order``. The receiver asks for the receipt and the credits it owes.
order_sale_restored = Signal()
# Dispatched when a confirmed charge was flagged as not matching its order
# (``PaymentReviewService.flag_payment_mismatch``), inside the settlement's
# transaction. Keyword arguments: ``order_id``, ``payment_id``, ``provider``,
# ``observed`` (``Money`` or a text) and ``expected`` (``Money``). The receiver
# queues the staff alert after the commit.
payment_mismatch_flagged = Signal()
# Dispatched the first time an order gets a tracking number / carrier.
# Kept distinct from ``order_shipped`` (which fires on status transition
# to SHIPPED) because admins sometimes add tracking before flipping
# status, or flip status before tracking arrives — the two events are
# naturally separate from the shopper's point of view ("we marked it
# shipped" vs "here's how to track it").
order_shipment_dispatched = Signal()
# Dispatched once the courier's answer to the shipment cancel of a canceled
# order is recorded (``ShipmentCancellation._record_shipment_cancel``), after the
# write commits: what the order's receipt becomes depends on it.
order_shipment_cancel_answered = Signal()
# Dispatched when a carrier reports that an order's undelivered parcel is back
# at the store (``ParcelOutcome.RETURNED``), inside the transaction that
# records it, whatever the order's status is then: it is RETURNED once the
# parcel is on its way back, days before the store has it. A signal and not a call, because a carrier knows nothing of receipts.
order_parcel_returned = Signal()
# Dispatched when a refund attempt settles: its money moved
# (``LedgerEntries.settle_attempt``, the stored-value return in
# ``RefundPayout``), however the result arrived (the dialog, a provider's
# webhook, the reconciliation). Keyword argument: ``attempt``.
refund_attempt_settled = Signal()
# Dispatched when a refund lets go of money it claimed: the provider refused
# an attempt, staff or the reconciliation recorded it as not made
# (``refund_reconciliation._decline``), and with it, in ``refund_order``, the
# shares after it that were never sent. Once per refund, not per share.
# Keyword argument: ``attempt``, the one that was answered.
refund_attempt_declined = Signal()
