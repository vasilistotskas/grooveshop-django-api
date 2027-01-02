# Order system: state machines

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 2. State machines

### 2.1 OrderStatus transitions (`ALLOWED_TRANSITIONS` in `src/order/lifecycle/service.py`, read by `OrderLifecycleService.update_order_status`)

```text
PENDING → PROCESSING → SHIPPED → DELIVERED → COMPLETED
   │           │           │          │
   │           │           │          └──► RETURNED → REFUNDED
   │           │           └──────────► RETURNED → REFUNDED
   │           └──► CANCELED   (cancel_order only)
   └──► CANCELED               (cancel_order only)
```

- `OrderLifecycleService.update_order_status(order, new_status)` validates
  every transition against this table.
- **CANCELED is not in the table.** A cancel releases stock, settles or refunds
  the payment and records `metadata['cancellation']`, so the only way into
  CANCELED is `OrderCancellation.cancel_order` ([§7.1](cancel.md)).
  `update_order_status(order, CANCELED)` raises `InvalidStatusTransitionError`
  for every caller, and the staff endpoint
  `POST /api/v1/order/{id}/update_status` answers it with 400
  `cancel_through_cancel_action` ("An order is canceled through its cancel
  action…"). Until this was closed the endpoint wrote the label alone: the
  stock stayed held and a paid order kept the customer's money
  (`tests/integration/order/test_update_status_does_not_cancel.py`).
- Terminal states: `COMPLETED`, `CANCELED`, `REFUNDED`. No exit.
- **Who moves an order on by hand** reads one set of rules,
  `src/order/lifecycle/next_steps.py`: `next_statuses` (the moves forward of the
  table; none for an order that has not left and ships nothing,
  `why_not_sent`), `step_effects` (what the move sets off), `payment_note` (what
  is known of the payment) and `dispute_note` (a dispute open on it, a warning
  and not a refusal). An AI app
  (`src/agent/actions/orders.py`) and the order's admin page use them.
  - **The order's page** (`src/order/admin/order_next_step.py`, its dialogs in
    `next_step_forms.py`) shows the steps of `staff_steps` as its first buttons,
    the next one primary, and on a narrow screen also above the summary cards:
    "Start processing" and "Ship" (pending), "Ship" (processing), "Delivered"
    (shipped), "Completed" (delivered). Before "Completed" comes "Confirm payment
    received", as the primary one, while the cash of a delivered order is for
    staff to record (also on a completed one, which has no other step) (`cash_to_confirm`,
    [another courier's cash](other-couriers-cash.md)). "Ship" from PENDING goes through
    PROCESSING in one act, with nothing said to the customer of it
    (`order.lifecycle.tracking.advance_to_shipped`).
  - "Ship" takes a courier and a tracking number, both or neither. The couriers
    offered are the ones with a tracking link (`src/order/couriers.py`, which the
    API's `tracking_url` reads too); another one is written by name. With
    neither, the order's page says that the customer was not told
    ([§6](emails-and-notifications.md)).
  - With a live voucher (`ShippingService.live_vouchers`) none is asked for,
    unless the voucher cannot be canceled any more: another parcel may then go
    in its place, so its number is offered and can be written over. The dialog
    says what its carrier knows (`VoucherState`): issued, with the
    shipment's own number, which is what goes on the order; requested, its number
    still to come; or unknown, with a link to the shipment, where staff settle
    it. The number of a canceled voucher is not offered and is refused when typed
    (`order.edit_rules.tracking_refusal`; the API answers
    `canceled_voucher_number`). An order whose voucher is still to be requested
    is told apart: none is requested once it ships ([§5](shipping.md)).
  - An order that ships nothing (`Order.ships_nothing` before it left: its
    payment went back in full, whatever its pay way, or its online payment was
    canceled with nothing collected) has no step, and its page says why.
  - A dialog posts back the order as it showed it, and the answer is judged
    under the row locks of the order and then its shipments (`shipping.locks`), so
    a voucher canceled meanwhile waits for the answer. An order that moved since (a
    second tap, a second person, a page left open, a voucher issued or canceled, a
    dispute opened) is left as it is and a
    message says so. It is a message and not a refused permission because the
    dialog's request shows nothing of a 403.
    A step opened by its address on an order that does not take it answers with
    the reason and nothing to press.
  - The list's bulk actions stay. They move one status at a time and leave an
    order that ships nothing as it is, with the same reason.
- **Back from RETURNED or CANCELED** leads one step alone, outside
  `ALLOWED_TRANSITIONS`: staff say that the customer kept the goods of an order
  that closed unpaid, or whose payment had all gone back, and paid for them in cash
  (`order.lifecycle.kept_goods.customer_kept_the_goods`), and the order is
  DELIVERED and paid ([§7.4](kept-goods.md)).
- `→ REFUNDED` is refused (`RefundOutstandingError`, in `update_order_status`,
  so the admin "Mark as refunded" action and every other caller) while
  `PaymentLedger.refund_open(order)` (refundable money, or a paid provider
  order whose capture was never recorded): the status says the customer was
  paid back, and the loyalty reversal and the "your refund has been processed"
  status email follow it. Refund first ([§7.2](refunds.md)); an order with
  nothing collected (a refused parcel that came back) closes freely. An order
  paid entirely with gift cards and points has no provider payment, and it is
  open until its stored value has gone back (`refund_open` counts it): staff
  refund it through the Refund action (value-based, [§7.2](refunds.md)), which
  credits the cards and restores the points, and only then can it be closed as
  REFUNDED.
- Auto-transitions wired in code:
  - `PENDING → PROCESSING` on COD voucher mint
    (`shipping.parcel_reports.start_processing`, which both carriers call).
  - `PROCESSING → SHIPPED` from carrier events
    (`shipping.parcel_reports.move_order`, which both carriers call). Every
    carrier event moves the order only while it follows that parcel
    ([§5.6](replaced-parcel.md)).
  - `SHIPPED → DELIVERED` from carrier events.
  - `DELIVERED → COMPLETED` for paid orders
    (`OrderLifecycleService.maybe_advance_to_completed`), applied inline by the carrier
    poll and the COD reconcile and swept hourly by
    `order.tasks.complete_paid_delivered_orders` for everything that lands
    outside those two moments (a payment entered by hand, a webhook after
    delivery, an inline attempt that failed once). Paid is
    `order.lifecycle.confirmation.payment_went_through`, whatever the pay way:
    COMPLETED, or PARTIALLY_REFUNDED on an order that was marked paid. So an order
    completes also when part of it went back first: a card payment refunded in part
    before the delivery, or a gift card given back before the courier's cash came.
    It earns no points then (`loyalty.services.reversal_due`), unless the refund
    fails later and nothing else is back: `order_refund_reversed` gives them
    then, once, to an order that is completed. One refunded in full
    stays DELIVERED for staff, and so does one that only a payment of another amount
    came for: its payment stays PENDING. A refund of that payment moves it only when
    the store had sent the goods for it ([§7.3](payment-ledger.md)).
  - `PROCESSING → SHIPPED` also from an ACS `attempted` state: a failed
    delivery attempt proves the parcel shipped, even while ACS holds it
    for days. And a shipment the summary still
    calls `new` is lifted to `in_transit` when `ACS_TrackingDetails` holds any
    checkpoint that is not a print (`_has_left_sender`), because ACS reports
    `shipment_status=5` / `delivery_flag=0` / no reason for a parcel waiting at
    a Smartpoint.
  - A CANCELED shipment state (only ever produced by the admin retire action or
    a voucher cancel, never by tracking) routes the order through
    `OrderCancellation.cancel_order` (`OrderCancellation.cancel_for_dead_shipment`,
    `refund_payment=False`: a paid order logs a WARNING, shows in "Canceled
    orders to refund" (`OrderQuerySet.refund_owed`) and staff refund it) —
    stock back, payment settled, cancellation recorded — never a bare status
    write. Reached from `manage.py reconcile_acs_order_status`, and only for an
    order not yet shipped (`AcsOrderStatus.order_status_for_shipment_state`): a
    voucher retired after the order shipped is a fact about the voucher, so the
    order keeps its status and the replay lists the pair as its own
    informational line (dry run and `--apply`;
    `AcsOrderStatus.voucher_retired_on_shipped_order`), not as drift.
  - A BoxNow `canceled` parcel event (webhook or poll) **never moves the
    order** (`BoxNowTracking._order_status_for`). BoxNow defines it
    as "Parcel has been canceled by the sender" (Webhook-Based Parcel Tracking
    Guide v1.4.6, p. 2; API Manual v7.2, §6.5.3, p. 49), and the sender is the
    store: the event reports a decision the store already made. The shipment is
    recorded CANCELED. An order that was canceled has nothing left to do (its
    `cancel_order` already ran); a PENDING / PROCESSING order keeps its status,
    its stock and its payment, and needs follow-up (§2.3) until staff create a
    new parcel ("Create BoxNow parcel now", [§5.2](shipping-boxnow.md)) or
    cancel the order; a shipped one is logged and left alone (owner decision).
    Canceling the order through `cancel_for_dead_shipment` on the event would
    lose the order of a staff member who canceled a parcel to replace it, and
    could cancel an order before the customer's own cancel (which refunds)
    reached its lock.
  - Carrier bridge: when a carrier reports DELIVERED or RETURNED while the
    order is still PENDING/PROCESSING (state jump between polls / missed
    webhook), `move_order` walks the missing SHIPPED step
    first. The SHIPPED hop is customer-silent on the RETURNED path
    (`update_order_status(..., silent_for_customer=True)`) — prod orders 179 &
    189 (2026-07) were stuck because the direct PROCESSING → RETURNED was
    rejected forever.

### 2.2 PaymentStatus transitions

No explicit table — flips are direct assignments. Common paths:

| From → To | Trigger |
|---|---|
| `PENDING → COMPLETED` | `Order.mark_as_paid()` (called by Stripe + Viva success handlers, COD reconcile). For a card order, the path that settles it also confirms it (`OrderLifecycleService.confirm`: `Order.confirmed_at`, claimed once), which is when the customer and the store are told ([§6](emails-and-notifications.md)) |
| `PENDING → FAILED` | `PaymentSettlementService.handle_payment_failed` (Stripe `payment_intent.payment_failed` of the intent the order holds; another's leaves a line on the history, [§4.1](payments.md)), Viva's 1798; a poll that reads the payment failed or canceled (`PaymentPollService._apply_polled_payment_status`, [§4.1](payments.md)). Recorded only: nobody is emailed or notified |
| `COMPLETED / PARTIALLY_REFUNDED → PARTIALLY_REFUNDED / REFUNDED` | Every refund path writes a `PaymentTransaction` REFUND row and `LedgerEntries.record_refund` derives the status from the ledger's sums in that one place ([§7.3](payment-ledger.md)): `RefundService.refund_order` (the in-app refund, the staff "Refund" action, a cancel), `handle_stripe_refund_made` ([§4.2](payments.md)) and the Viva reversal webhook (`_handle_reversal_created`, event 1797, [§4.3](payments-viva.md)). (continues under the table) |
| `PENDING / PROCESSING / FAILED → CANCELED` | `Order.save()` on the `status → CANCELED` **or `RETURNED`** transition (`PAYMENT_CLOSING_STATUSES`, `Order.settle_unpaid_payment`, `src/order/models/order.py`) — one save shared by the service, the admin form and any script, never a second save from the cascade (that re-fires the transition). (continues under the table) |
| `PENDING → COMPLETED` | `shipping.parcel_reports.record_collected_cash` (ACS's COD reconcile, BoxNow's delivery). After the order closed unpaid the payment stays CANCELED and the money is owed back ([§5.6](replaced-parcel.md), row 12) |
| `CANCELED → COMPLETED` on a CANCELED order | `PaymentReviewService.record_payment_after_cancel` — a confirmed Stripe (`handle_payment_succeeded`, `checkout.session.completed`) or Viva (`viva_settlement.handle_payment_created`) charge for an order that is already canceled. (continues under the table) |

**Starting a payment.** A FAILED payment stays FAILED until a new attempt
settles it: the shopper opens a new hosted link (`create_checkout_session`)
and its webhook moves the payment on; no path writes the payment back to
PENDING. The
endpoint that starts a payment (`create_checkout_session`) asks
`PaymentStartService.refusal`
(`src/order/payments/start.py`; the view words each `PaymentRefusal`): a paid
order gets 400 "This order has already been paid.", a CANCELED or otherwise
advanced one 400 "This order is no longer open for payment." — before the
provider is called, because `cancel_order` settles an unpaid payment to
CANCELED too, and reopening it would let a charge land on a dead order. The
provider call itself runs unlocked; `create_checkout_session` then records
its session through `OpenPayment.lock_unchanged`, which locks the row and,
if its status, payment status, payment id or recorded session changed
meanwhile (a cancel, a webhook, a concurrent link request), records nothing:
`PaymentStartService.open_hosted_checkout` answers with the session a
concurrent request recorded, or the view with 409
`order_changed_during_payment`, and the link it opened reaches nobody
([§4](payments.md)).

**`COMPLETED / PARTIALLY_REFUNDED → PARTIALLY_REFUNDED / REFUNDED`.**
PARTIALLY_REFUNDED while part of what was captured is still refundable,
REFUNDED once none is. Only of an order that was paid: a refund of a payment of
another amount, which the store did not accept, leaves the payment as it was
([§7.3](payment-ledger.md)). An order can go through PARTIALLY_REFUNDED any number of
times.

**`PENDING / PROCESSING / FAILED → CANCELED`.** An order that closes unpaid
owes nothing, so its financial state is final too: a canceled order
(`0057_settle_canceled_unpaid_orders` backfilled 78 rows) and a refused or
uncollected COD parcel that came back RETURNED
(`0058_settle_returned_unpaid_orders` backfilled 34). The same save stamps
`Order.closed_unpaid_at`, once: when the order closed, for the turnover report.
Giving back a gift card or points later leaves the payment CANCELED
(`PaymentLedger.refund_status`). A PAID return keeps
COMPLETED until the refund moves it to REFUNDED.

**`CANCELED → COMPLETED` on a CANCELED order.** Checked **before** the
settled-state guard (`PaymentReviewService.is_payment_after_cancel`), because a
canceled order always carries a settled payment and behind the guard the charge
was dropped with a WARNING. Books the money (`mark_as_paid`), appends the
charge to `metadata[PAYMENTS_AFTER_CANCEL_KEY]` (one entry per charge: an order
can take several), logs ERROR, notes the order and sends the signal
`payment_after_cancel_recorded`, whose receiver queues the ops email after the
settlement commits (see [§4.1 of payments](payments.md)); the order stays
CANCELED and nothing ships. Idempotent per payment id, for every charge recorded
after the cancel, an earlier one redelivered after a later one included. A
REFUNDED / PARTIALLY_REFUNDED canceled order still ignores a stale success.

`Order.clean()` refuses a COMPLETED payment with `amount_due` 0.00
unless deductions cover the whole total (`Order._payment_consistency_errors`).
The error is the whole order's (`NON_FIELD_ERRORS`): the admin shows both
fields read-only, and a form error on a field with no input makes the save
a 500. It is not a `CheckConstraint`: the total is a sum over the order's
lines.

### 2.3 The follow-up flag (`src/order/lifecycle/follow_up.py`)

A shopper who ordered N calendar days ago and still has no parcel is about
to write in, and an open order whose parcel was canceled ships nothing
until someone decides. So may one whose parcel its carrier reports as late.
The admin flags all three. It is computed, never stored:
no column, job or email, and the flag disappears by itself when the order
is delivered, completed, returned, canceled or refunded, when its canceled
parcel is replaced, or when its late one is on its way again.

An order needs follow-up when it is not an online order still waiting for
its payment (below) and **any** of these holds:

- **It waited.** It was placed on a store-timezone day at least
  `ORDER_FOLLOW_UP_DAYS` days ago (store setting, default 7, `0` switches
  this part off). Whole calendar days: an order placed on day D is flagged
  from 00:00 on day D+N, not 24 h × N after it was placed
  (`follow_up_cutoff`). Its status is PENDING, PROCESSING or SHIPPED
  (`OrderStatus.get_status_groups()` `needs_processing` + `in_transit`).
- **Its parcel was canceled while it is open.** Its status is PENDING or
  PROCESSING and its carrier shipment is canceled, whatever its age and
  whatever `ORDER_FOLLOW_UP_DAYS` says (`canceled_shipment_q`). Each
  carrier answers through its adapter
  (`ShippingCarrierInterface.canceled_shipment_q`, OR-ed by
  `ShippingService.canceled_shipment_q`, so `order` never imports a
  carrier app): BoxNow matches a `canceled` parcel, which leaves its
  order open (§2.1); ACS keeps the default `None`, because its canceled
  shipment cancels the order (`cancel_for_dead_shipment`). Staff create a
  new parcel ("Create BoxNow parcel now", which moves the shipment back to
  `pending_creation`) or cancel the order; either clears the flag.
- **Its parcel is late and may still arrive.** Its status is PENDING,
  PROCESSING or SHIPPED, it follows that parcel, and the carrier says that the
  parcel was not collected in time or that it is looking for it
  (`late_parcel_q`, `shipping.enum.MAY_STILL_ARRIVE`; [§5.6](replaced-parcel.md)),
  whatever the order's age. The customer may need a call.

The unpaid-online exclusion, for all three:

- it is not an online order still waiting for its payment
  (`OrderQuerySet.awaiting_online_payment()`: `pay_way.settlement=online`
  and `payment_status` not in `SETTLED_PAYMENT_STATUSES`). An unpaid card
  order is an abandoned checkout, not a parcel to chase.
  `Order.awaits_online_payment` is the same rule for one loaded row.

The rule is one queryset, `OrderQuerySet.needing_follow_up(now)`; the
changelist's `with_follow_up()` annotation (`needs_follow_up`, no query
per row), the "Needs follow-up" filter (`follow_up=yes|no`) and the
`follow_up_orders` dashboard counter all read it, so they cannot disagree.
The changelist shows a blue "Follow up" badge beside the status; the
change page adds a read-only line with the reason ("Not shipped yet" for
PENDING/PROCESSING, "In transit" for SHIPPED), since when, and the
carrier's last event (`AcsShipment` / `BoxNowShipment.last_event_at`); for
a canceled parcel the line says so and names the two ways out instead of a
date (`has_canceled_shipment`), and for a late one what the carrier says of it
(`late_parcel`). The counter is a row of the dashboard's
"Needs attention" list linking to the filtered list; a `BoxNowShipment`
write refreshes it (`depends_on`). The Orders sidebar badge keeps the
pending count.
