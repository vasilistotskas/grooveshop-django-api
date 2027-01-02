# Order system: cancellation

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 7. Cancellation + refund flows

This file holds the cancel paths. Refunds are in [`refunds.md`](refunds.md)
and [`refund-execution.md`](refund-execution.md) (§7.2), the payment ledger
in [`payment-ledger.md`](payment-ledger.md) (§7.3) and the tax documents in
[`fiscal-mydata.md`](fiscal-mydata.md) (§7.4).

### 7.1 Cancel paths

- **Customer** (the owner, or a guest holding the order's uuid; a guest's uuid
  works for `GUEST_ORDER_ACCESS_DAYS` after the order, see
  `Order.opens_for_guest`; on a store without customer accounts every order
  is a guest's, `Order.served_as_guest`): `POST /api/v1/order/{id}/cancel` →
  `OrderCancellation.cancel_order(order, reason, refund_payment=True, customer_initiated=True)`.
  The courier is asked first, see §7.1.1. Who may cancel is decided by the
  object permissions of `get_object` alone (the view checks nothing more).
- **Agent gateway:** `GET /api/v1/agent/internal/order/{uuid}`, with its shared
  secret in `X-Internal-Token`, reads an order an agent placed
  (`OrderAttribution` source type `agent`; any other order answers 404),
  whatever its age or owner, because it reports an order to the platform for as
  long as the order moves. A uuid a client hands the gateway goes to the guest
  route instead and keeps its limit.
- **Store staff**: the same endpoint, with `customer_initiated=False` — the
  view takes it from `is_store_staff(request.user)`, never from `is_staff`.
- **Admin**: same `cancel_order` (`customer_initiated=False`) via the "Cancel
  selected orders and restore stock" action. The first press changes nothing:
  a page (`order.admin.bulk_question`) names each order, says what its
  customer gets (`OrderCancellation.refunds_on_cancel` is the refund's own
  condition; an order never confirmed is canceled without an email) and names
  apart the ones it leaves as they are. The answer carries each order as it was
  shown: one whose status or payment moved meanwhile is named and left alone.
  `cancel_order(only_as_given=True)` asks that again under the order's lock
  (`OrderMovedError`), since a batch waits on a provider for each order. "Mark as
  returned" and "mark as refunded" ask the same way, and "mark as shipped" does
  when it would end a voucher's request ([§5](shipping.md)). The change form's
  `status` field is **read-only**: a form save wrote the column straight to the
  row, bypassing both `cancel_order` (so no stock restore) and the transition
  table in `update_order_status`. Every other transition is an action too (`mark_as_processing` … `mark_as_returned`,
  `mark_as_refunded`), routed through `update_order_status`. RETURNED and
  REFUNDED deliberately leave stock alone ([§5.1](shipping-acs.md)).
- **Auto**: `auto_cancel_stuck_pending_orders` Celery beat (every 15 minutes) —
  cancels an unpaid online order once its payment hold has ended
  (`customer_initiated=False`), see §7.1.0.
  An unpaid online order holds its stock until then, so how many one customer
  can have waiting is bounded per store: `ORDER_MAX_UNPAID_ONLINE_ORDERS`
  (default 5, `0` = off; `AgentCheckout._enforce_unpaid_order_limit`, checked in
  `create_order_from_cart` for online methods only). The customer is
  the account, or the email for a guest (ASCII case aside,
  `email__same_mailbox`). The two are deliberately not counted together:
  an address typed at a checkout proves nothing about who typed it, so it
  must not count against the person who has it, nor say anything about them.
  Every PENDING order
  still awaiting its online payment counts
  (`Order.objects.awaiting_online_payment()`: payment pending, processing or
  failed, since a failed attempt keeps its stock until the sweep); offline
  (COD), paid and canceled ones do not. A PENDING order whose payment is
  PROCESSING is in neither sweep bucket: it counts until its final webhook
  lands or the customer cancels it. An order over the
  limit is refused with a plain message. Counted under the cart lock, so two
  carts of one customer racing can overshoot by the number in flight. The
  cart's orders that the new one replaces (next) are not counted.
  An order the agent gateway places has a second bound, per cart: none while
  an earlier order of that cart awaits its online payment
  (`cart_has_unpaid_order`, [§3.2](creation-repeats.md)). It replaces
  nothing, so that bound leaves no order out.
- **Replaced**: a changed checkout of the same cart cancels the cart's unpaid
  online orders (`supersede.replace`, `customer_initiated=False`,
  `refund_payment=False`), inside the transaction that creates the new order
  and only once their payment was ended at the provider ([§3.2](creation-repeats.md)).
  Here alone a product that could not be restocked refuses the cancel: every
  other caller has it logged and the order canceled.
- **Carrier-driven (ACS only)**: `OrderCancellation.cancel_for_dead_shipment`
  (`customer_initiated=False`, `refund_payment=False`; the shipment is already
  canceled), called by the ACS status sync for a CANCELED shipment of an order
  not yet shipped ([§2.1](state-machines.md)). The courier is not asked to
  cancel, before or after: the order records
  `shipment_cancel = {attempted: false, dispatched: true}`
  (`SHIPMENT_ALREADY_CANCELED`), so no courier call runs inside the tracking
  sync's transaction. That sync locked the order before the shipment
  ([§5](shipping.md), lock order), so the cancel it runs waits on nobody
  who waits on it. An order whose status no longer allows a cancel raises
  `OrderNotCancelableError`; any other `OrderCancellationError` is a cancel
  that failed on the way.
- **Not a cancel path: a BoxNow `canceled` parcel event.** It records the
  shipment CANCELED and leaves the order to the customer, staff or the sweep
  above ([§2.1](state-machines.md)). An open order behind it needs follow-up
  ([§2.3](state-machines.md)). So a customer cancel whose parcel event lands
  before the order row is locked (§7.1.1, step 4) still cancels and refunds.
  If the event canceled the order, it would do so without a refund, and the
  customer's own cancel would then fail its status check.

There is no other path. `update_order_status` refuses CANCELED
([§2.1](state-machines.md)), the admin change form cannot write `status`, and
the order write serializer keeps it read-only, so `cancel_order` is the only
code that sets it on an existing order. `order_canceled` fires on every cancel for the gift-card credit and
the loyalty reversal.

`customer_initiated` is a required decision for every caller that is not a
customer: it defaults to `True`, so a caller that forgets to choose is held to
the courier's answer (§7.1.1) rather than silently skipping it.

`cancel_order`:
0. Customer only: asks the courier to cancel the voucher before anything else
   (§7.1.1). No lock is held and no transaction is open for that call.
1. Locks order row.
2. Locks every product it touches in pk order (`StockManager.lock_products`,
   [§3.1](creation.md)), then releases stock + reservations
   (`StockManager.increment_stock`, `release_reservation`).
3. Sets `status=CANCELED` (the save settles an unpaid `payment_status` to
   `CANCELED` — `Order.settle_unpaid_payment`), records
   `metadata['cancellation']`.
   A staff / system cancel also sets `metadata['shipment_cancel_pending']`
   in this save: the courier is still to be asked (§7.1.2). The transaction
   commits here. It never calls the courier.
4. Staff / system only, after the cancel has COMMITTED: cascades to the
   courier voucher via `cancel_attached_shipment` →
   `ShippingService.cancel_shipment`, with no transaction open and
   no row locked (§7.1.2). Records the dispatch outcome on metadata. A carrier
   rejection (e.g., voucher already in pickup list) does not undo the cancel:
   it is logged, kept in
   `metadata['cancellation']['shipment_cancel']['error']`, left as a staff-only
   `OrderHistory` NOTE
   (`Order canceled, but the courier did not cancel the parcel: …`), and the
   admin "Cancel selected orders" action raises an error message for it. A
   courier that gives no answer is asked again for a while instead (§7.1.2).
   For a customer cancel the courier already confirmed in step 0, so the
   outcome is recorded up front, in step 3, and the cascade skips.
5. After the cancel has COMMITTED, optional refund via `refund_order`
   (`OrderCancellation._refund_canceled_order`; `refund_payment=True`, and the order
   is paid or the ledger still holds refundable money, so an order a provider's
   dashboard already refunded in part gets the rest back, not nothing). The
   refund is its own claim, call and record ([§7.2](refund-execution.md)): no
   transaction is open while the provider answers. A refund refused before any provider is asked (a
   dispute is open, nothing left, no credentials) is written to the order's
   history in plain words and reported as
   `refund_info = {"refunded": False, ...}`; for a dispute
   `refund_info["dispute_open"]` is true, the history says the refund waits
   until the dispute closes, and the admin cancel action says the same.

**The receipt of an order canceled before its parcel left.** Where the
platform issues the store's receipts, a courier or locker order's receipt
(with movement indication) is registered when its voucher or parcel is
created and handed to the customer only when the parcel leaves. So every
cancel path above (customer, staff, the auto-cancel sweep, ACS's dead
shipment) goes through `_cancel_order_locked`, which sets that receipt aside
under its lock on the order row, before the save that asks for the credits
(`receipt_rules.hold_receipt_for_cancel`, `Invoice.cancel_requested_at`): no
credit can be created for it and no email sent between the cancel and the
hold; a receipt that already has a credit document (money went back before
the pickup) is not set aside and is credited for the rest. `order_canceled`,
after the commit, queues the settle.
Once the courier's answer is recorded (step 0 for a customer; step 4 or
`finish_pending_shipment_cancels` otherwise, where `_record_shipment_cancel`
sends `order_shipment_cancel_answered`), `order.tasks.settle_canceled_receipt`
cancels the receipt in myDATA when the courier stopped the parcel or there was
none, and releases it to the refund and credit path, and to the customer, when
the courier refused or never answered, since the goods may be moving.
myDATA's silence keeps it set aside and is retried by
`retry_receipts_with_mydata`; only AADE's refusal sends it the credit path,
with the reason in an order note, and only after AADE confirmed it holds no
cancellation of it already. The cancel and the refund never wait for either.
Detail: [§7.4](fiscal-movement-receipts.md).

**Don't bypass**: do not call `order.save(update_fields=['status'])` directly
to cancel — you'll skip the stock release, the refund, the cancellation record
and the courier, and nothing catches it afterwards. Always go through
`OrderCancellation.cancel_order`.

### 7.1.0 The payment hold: stock is released when the payment link expires

An online-payment order reserves its stock at creation, so how long it may wait
for its payment is how long anyone can lock stock without paying. The hold is
**short, and ends exactly when the payment can no longer succeed**
(`src/order/payments/payment_hold.py`). Releasing earlier would let a payment succeed on
an order whose stock is gone (a paid-but-canceled order,
[§2.2](state-machines.md) `record_payment_after_cancel`); releasing later only
locks stock.

- **One window, handed to the provider.** `ORDER_ONLINE_PAYMENT_HOLD_MINUTES`
  (per store, default 30; the validator accepts 30 to 1092) is passed as the
  expiry of the payment link or session on every path that opens a payment:
  `OrderViewSet.create_checkout_session` (hosted Stripe Checkout Session and
  Viva payment order), the one way a shopper pays an order
  ([§3.1](creation.md)).
- **What each provider does with it.**
  - Viva Smart Checkout: `paymentTimeout` on `POST /checkout/v2/orders`,
    **seconds**, default 1800, `65535` = never expires. After it expires the
    shopper must return to the store and start checkout again, and Viva sends
    **no** webhook for the expiry. Before this change the store never sent it,
    so every Viva link already died after 30 minutes while the order kept its
    stock for 24 hours.
  - Stripe Checkout Session: `expires_at`, a Unix timestamp **30 minutes to 24
    hours** after Stripe receives the request (default 24 hours). A request
    closer than 30 minutes is refused, so the provider asks for at least 31
    minutes; the default 30 minute hold therefore lasts 31 minutes on Stripe.
    An expired session sends `checkout.session.expired`, and a customer opening
    it sees an expired message.
  - Stripe PaymentIntent the order holds (an older order still holding a
    client-confirmed intent, which checkout does not create): a PaymentIntent has no expiry, so the sweep
    cancels it (`StripePaymentProvider.close_payment`, reason `abandoned`)
    before it releases the stock. A succeeded intent is settled first (the
    sweep reads it before it cancels anything); one Stripe will not cancel
    (processing) leaves the order open for its webhook, and the sweep reports
    `skipped_open`. A hosted link opened for such an order closes the intent
    first the same way (`PaymentStartService.open_hosted_checkout`), so the two are
    never payable together.
- **The expiry actually applied is the one stored.** The provider returns
  `expires_at` (Stripe's own value; for Viva, the reply time plus the timeout,
  never earlier than Viva's clock) and the caller stores it in
  `Order.payment_hold_expires_at`, so the two always end together even where
  the provider moved it. A new link or session replaces it. Until a payment is
  opened the hold runs from `created_at`.
- **The total is bounded.** `ORDER_ONLINE_PAYMENT_MAX_HOLD_MINUTES` (default
  60, at least the hold) caps the hold from the order's creation: a new link
  asks for `min(now + hold, created_at + max)` (Viva is told the remaining
  seconds), so retries cannot chain the stock lock. When no link fits any more
  the endpoint answers 400 `payment_window_expired` before the provider is
  called: for `create_checkout_session` once the limit has passed, and
  also when less than the provider's `min_hosted_session` is
  left (Stripe: 31 minutes, because a shorter session cannot be opened and a
  longer one would outlive the limit). A retry inside the window works as
  before. The shopper places a new order from their cart: the cart is kept
  while an order awaits its payment and a cancel leaves it alone. Orders
  stamped by migration `0083` carry `created_at + 24h`, so a retry on one older
  than the maximum is refused too.
- **The sweep.** `ORDER_ONLINE_PAYMENT_GRACE_MINUTES` (default 5; the validator
  accepts 0 to 60, `payment_hold.MAX_GRACE`) is added to
  the stored instant, and the 15 minute beat adds its own slack, so a
  confirmation already on its way reaches an open order. Only unpaid (`PENDING`
  / `PENDING`) orders of an `ONLINE` pay way are swept, and such an order was
  never confirmed, so its cancel is silent to the customer (no CANCELED email
  or toast, [§6](emails-and-notifications.md)) while its stock and holds are
  released. A `PENDING` order whose payment FAILED is swept only if its
  current pay way is online or missing (a deleted pay way may have been
  online). One that staff changed to courier cash, carrier collection or a bank
  transfer ([§4.5](pay-way-change.md)) still expects its payment
  ([§4.4](payments.md)), so the sweep leaves the order open. A failure qualifies for the sweep
  `ORDER_AUTO_CANCEL_FAILED_PAYMENT_MINUTES`
  (default 30) after the failure: a failed attempt does not end the payment,
  the shopper may confirm the same PaymentIntent with another card or retry the
  same Viva payment order. Both buckets first read the provider for a payment
  it took whose webhook never landed (`order.payments.settlement`), and settle
  one through the code that webhook runs: Viva's charges listed on the order's
  payment orders (`GET /api/transactions/?ordercode=`) as Transaction Payment
  Created events (`viva_settlement.apply_event`), a succeeded Stripe intent
  through `handle_payment_succeeded` and a paid Checkout Session through the
  `checkout.session.completed` code (`stripe_settlement`). An intent that did
  not succeed still has the recorded session read: opening a hosted link
  cancels the open intent and leaves its `payment_id`. The order is then
  paid, never canceled unpaid, the webhook that arrives later is a no-op, and
  the sweep reports it as `settled`. Money the provider took that settles
  nothing (a Viva payment refunded or disputed before its webhook, one the
  checks refuse without a flag) flags the order once for the store's review
  (`flag_payment_mismatch`), also reported `settled`: a read-back settles,
  flags, or finds nothing taken, and never leaves an order for every run to
  repeat. Only a Stripe payment still in flight waits for its webhook
  (`skipped_open`). A provider that cannot be read leaves the order for the
  next run (`skipped_open`): a payment may have landed. Only then
  is the provider asked to close the payment (`close_payment(order)`): Stripe
  cancels the PaymentIntent and the
  order is canceled at once, whatever its hold says. A provider with nothing to
  cancel (Viva, whose payment order stays payable after a failed transaction
  until its own expiry; a hosted Stripe Checkout Session, which records no
  `payment_id` and ends at its `expires_at`) is closed once the stored hold
  (`payment_hold_expires_at`, plus the grace window) has ended and not before.
  A provider that cannot be built (its credentials were removed) cannot close
  anything and takes the same wait. A payment that is not closed (that wait, or
  a Stripe intent that is processing) leaves the order open for its webhook and
  counts `skipped_open`. The cancel itself is decided on the payment the order
  recorded before the provider was read (`OpenPayment`): under the row lock it
  is refused when another link or intent was recorded meanwhile, and the next
  run reads that one. It is refused too when staff changed the order's pay way
  meanwhile: a run reads its orders once and can take minutes. An order whose
  payment never completed is canceled only if its hold is still over under that
  lock: staff who changed the pay way and back gave it a new one.
- **What a client reads.** The order detail (`OrderDetailSerializer`:
  the owner's and staff's `GET /order/{id}`, the guest route
  `GET /order/uuid/{uuid}`, the agent gateway's
  `GET /agent/internal/order/{uuid}`) serves two instants, each null for
  the orders it does not describe, and the two sets differ (a third field,
  `paymentAwaitsReview`, tells a charge waiting for the store apart from the
  other nulls of `paymentDecidedBy`, `docs/order/payments.md`):
  - `paymentHoldExpiresAt` (`payment_hold.hold_ends`): when the last link
    stops being payable, `payment_hold_expires_at`, or `created_at` plus the
    hold before any link was opened. Set for every order that is `PENDING`,
    of an `ONLINE` pay way, with a payment that is not final
    (`payment_hold.awaiting_payment`, the one-order form of
    `holding_stock_for_online_payment`), and null for any other.
  - `paymentDecidedBy` (`payment_hold.decided_by`): when the scheduled sweep,
    running normally, will have decided the order (canceled it if it is
    still unpaid). It is computed on every read, from the same querysets the
    sweep selects with (`payment_hold.swept_orders`: `unpaid_online_orders`
    and `failed_payment_orders`, less `payment_review_orders`; the sweep
    selects its due orders through `swept_orders` itself), so it is
    set for exactly the orders the sweep cancels: a `PENDING` order with a
    FAILED payment and no pay way included, so
    it can be set where `paymentHoldExpiresAt` is null. The run is the next
    one in the sweep's crontab
    (`CELERY_BEAT_SCHEDULE`, `payment_hold.SWEEP_ENTRY`) strictly after the
    hold plus the grace, for a FAILED payment after the later of that and
    `updated_at` plus `ORDER_AUTO_CANCEL_FAILED_PAYMENT_MINUTES` (a Stripe
    PaymentIntent or an order with no pay way is closed sooner, so it is the
    latest), and never before the read: an order whose run was missed (the
    sweep switched off, which sends no missed slot on resuming; beat or the
    workers down) or that a run left open (a row another run held, an
    error) gets the next run. So the instant moves later whenever the sweep
    is paused or a run is cut short. The run is the one beat sends
    (`payment_hold._next_sweep` steps through the crontab's own slots and
    compares them in UTC): beat reads Athens wall time, so in the hour the
    clock goes back it sends no run and an order due then waits for the run
    after it, and a slot in the missing spring hour runs at 04:00
    (`docs/scheduler.md`, Time zones). To the run is added its hard time
    limit, the worker's `CELERY_TASK_TIME_LIMIT` (the sweep sets none of its
    own, and a test holds it to that; the worker command passes no
    `--time-limit`): the prefork pool kills a run that passes it, counted
    from when the run starts, so every cancel the run makes has committed by
    then. The soft limit does not end the run (the sweep catches `Exception`
    per order, `SoftTimeLimitExceeded` included). A per-store run sent by the
    fanout carries no `expires`, so the time it waits in the queue before it
    starts is bounded by nothing and is not counted. Null where nothing will
    decide the order: the sweep does not cancel it (a payment the provider
    is `PROCESSING`, an order flagged `AMOUNT_MISMATCH_FLAG` and still
    undecided, which `paymentAwaitsReview` reports true), or its
    `scheduler.PeriodicTask` row is switched off or not created yet, or the
    settings no longer declare the entry while its row waits for beat to
    restart and delete it (`PeriodicTask.objects.is_on`, which
    `emails.gates.ScheduleGate` reads too).

  `create_checkout_session` also returns `expiresAt`, the expiry the provider
  applied to the link it just opened. The agent gateway publishes
  `paymentDecidedBy` as the checkout's `expires_at`, so a platform polls until
  Django has decided the order and keeps no window of its own.
- **A payment that still arrives after the cancel** is not lost: Viva
  `viva_settlement.handle_payment_created` and Stripe `handle_payment_succeeded` /
  `checkout.session.completed` route it to
  `PaymentReviewService.record_payment_after_cancel` ([§2.2](state-machines.md)): the
  money is booked, the order stays CANCELED, ops is alerted and the order
  appears in "Closed orders to refund". Stripe re-delivers a failed webhook
  for up to three days, and a late success is handled the same way.
- **Alert.** After each sweep, when `ORDER_UNPAID_ONLINE_ALERT_THRESHOLD`
  (default 25, `0` = off) or more online orders are still unpaid, the task logs
  `orders:unpaid_online_spike` at WARNING with `unpaid_online_orders` and
  `threshold`. The `GrooveShopUnpaidOnlineOrdersSpike` rule in
  `grooveshop-infrastructure` (`logs-alerting/vmrule-grooveshop-logs.yaml`)
  matches that message.
- **Replaces `ORDER_AUTO_CANCEL_PENDING_HOURS`** (the fixed 24 hours).
  Migration `0083` stamps the orders already waiting with `created_at + 24h` so
  none is released earlier than it was promised, and deletes the old setting
  row.

Sources:
[Viva payment order](https://developer.viva.com/apis-for-payments/payment-api),
[Viva Smart Checkout options](https://developer.viva.com/smart-checkout/smart-checkout-functionality-options),
[Stripe: managing limited inventory](https://docs.stripe.com/payments/checkout/managing-limited-inventory),
[Stripe: expire a Checkout Session](https://docs.stripe.com/api/checkout/sessions/expire),
[Stripe: cancel a PaymentIntent](https://docs.stripe.com/api/payment_intents/cancel).

### 7.1.1 A customer cancel asks the courier first

An order stays PENDING / PROCESSING from the moment its voucher exists until a
tracking poll sees the parcel move (voucher creation stores the tracking number
but does not advance the status). In that window the courier may already hold
the parcel, so a customer cancel is only accepted once the courier agrees:

1. `ShipmentCancellation._ask_courier_to_cancel` re-reads the order's status (an order
   that no longer allows a cancel gets the usual status error and the courier
   is not asked), then calls `ShippingService.cancel_shipment` — the same
   carrier path a staff cancel uses (`AcsVoucherRepairs.cancel_voucher`,
   `BoxNowCancellation.cancel_shipment`). An order with no voucher has nothing to
   ask, and goes on; a BoxNow shipment with no parcel number whose creation
   was sent is first looked up at BoxNow by `orderNumber`, and a parcel
   found there is cancelled like any other ([§5.2](shipping-boxnow.md)).
2. If the courier confirms, the order cancels and refunds as usual, and
   `metadata['cancellation']['shipment_cancel']` is
   `{"attempted": true, "dispatched": <bool>}`.
3. If the courier does not confirm, `cancel_order` changes **nothing**: no
   status, no refund, no shipment change, no history row. Which answer the
   customer gets depends on why, and every case has the body
   `{"detail": <translated message>, "error": {"type": ...}}`
   (`OrderCancelErrorType`, `OrderCancelErrorSerializer`). Branch on
   `error.type`, never on `detail`.
   - **The courier refused** (an ACS voucher already on an issued pickup list,
     a BoxNow parcel past `NEW`, any other carrier business error):
     `ParcelWithCourierError`, 400 `parcel_with_courier`. The customer is told
     to contact the store about a return.
   - **The courier gave no answer** (unreachable, timed out, HTTP 5xx, an
     auth-layer rejection such as ACS's sporadic 406s, missing credentials, the
     same cancel already in flight): `CourierUnreachableError`, 503
     `courier_unreachable`. Nothing is known about the parcel, so the customer
     is told to try again in a few minutes.
   - **Anything else** is a fault of ours, not the courier's answer: it
     propagates and the endpoint answers 500 through its error log.

   The split rides the carrier exception hierarchy: every carrier app's errors
   derive from `shipping.exceptions.CarrierError`, and the no-answer ones
   (`AcsRetryableError` and with it `AcsAuthError`, `AcsBusyError`,
   `AcsConfigError`, `BoxNowRetryableError`, `BoxNowBusyError`,
   `BoxNowAuthError`, `BoxNowConfigError`) also from
   `CarrierUnavailableError`. A new carrier gets the same answers by deriving
   its errors the same way.
4. The courier is asked before the order row is locked, so the order can move
   on while it answers; the locked re-check then refuses the cancel with the
   usual status error. The shipment was already canceled by then (at the
   courier, or locally when no voucher had been issued), so the order is live
   with no voucher behind it; any other failure of the locked cancel ends the
   same way. `ShipmentCancellation._note_shipment_canceled_without_order` logs an ERROR
   (the logged-errors alert) and leaves a staff-only NOTE
   (`The customer asked to cancel this order and its shipment was canceled, but the order itself was not canceled (its status is …)`)
   telling staff to create a new voucher. An order another request canceled in
   the meantime needs neither. A BoxNow order left that way also shows under
   follow-up ([§2.3](state-machines.md)) until it is re-issued or canceled.

Both carriers' cancel is idempotent on an already canceled shipment, so a
customer who retries after a cancel that stopped half way is not refused
(`BoxNowCancellation.cancel_shipment` returns on a CANCELED parcel, as
`AcsVoucherRepairs.cancel_voucher` already did).

### 7.1.2 A staff or system cancel asks the courier after it has committed

`_cancel_order_locked` holds the order's row lock and the locks of every
product it restocks. Calling the courier before it returns would keep all
those rows locked across the carrier's HTTP calls (BoxNow's lookup and
cancel, ACS's delete), the connection's `idle_in_transaction_session_timeout`
could end the cancel half way. The shipment is locked alone, after the
order's commit: every path that holds both takes the order first
(`shipping.locks.lock_with_order`). So:

1. **The cancel commits first.** Step 3 writes
   `metadata['shipment_cancel_pending'] = true`
   (`SHIPMENT_CANCEL_PENDING_FLAG`) with the status, in one save. That flag
   is the durable half of what follows.
2. **Then the courier is asked.** `cancel_order` registers
   `cancel_attached_shipment` with `transaction.on_commit`. A caller that
   holds no transaction (the cancel endpoint, the admin action) gets it run
   at once, before `cancel_order` returns, and reads
   `metadata['cancellation']['shipment_cancel']` on the order it gets back,
   as before. A caller that cancels inside its own transaction
   (`auto_cancel_stuck_pending_orders`, under its row lock) gets it run when
   that transaction commits. Either way no row is locked and no transaction
   is open while the courier answers, so each carrier's cancel runs its own
   three phases (lock, release, call, lock again).
3. **The answer is merged into the row as it is then.** The order can change
   while the courier answers, so `_record_shipment_cancel` reads the metadata
   again under the order's row lock, adds `shipment_cancel`, removes the flag
   and writes it, in one short transaction. The first answer recorded is the
   one kept.

What each failure does:

- **The courier refuses** (a plain `CarrierError`: the voucher is in a
  pickup list, the parcel is at a locker). That is its answer, and asking
  again gets the same one: the order stays canceled (and is refunded), the
  error is recorded in `shipment_cancel`, staff get the history note and the
  admin action's error message. The flag goes with the answer, and the
  return is staff's to arrange.
- **The courier gives no answer** (`CarrierUnavailableError`: unreachable,
  timed out, HTTP 5xx, an auth-layer rejection, missing credentials). That
  says nothing about the parcel, so it is not recorded as the answer while
  the retries last: the flag stays, the attempt is counted in
  `metadata['shipment_cancel_unanswered']` (`since`, `attempts`,
  `last_error`; `SHIPMENT_CANCEL_UNANSWERED_KEY`), and the sweep below
  asks again on each run. Staff are told at once, in one history note
  (`Order canceled, but the courier gave no answer to the parcel cancel:
  …`) and the admin action's warning, that the parcel is still live and
  can be collected meanwhile (a courier unreachable for us may still be
  doing pickups), so they call the courier when it must not ship; the
  retries stop it without them otherwise. Until `ORDER_SHIPMENT_CANCEL_RETRY_HOURS` (env,
  default 24; 0 asks once) after the cancel: then the last failure is
  recorded in `shipment_cancel` like a refusal, with the "did not cancel
  the parcel" note, and the voucher is staff's to cancel ("Cancel ACS
  voucher", "Cancel parcel via BoxNow API"). Before, the first timeout was
  final, and the parcel of a canceled order stayed live unless staff
  noticed the note. A courier that gives no answer in a sweep run is not
  asked about its other orders in that run (each would wait out the same
  timeout); an order whose retries are over (read when it comes up, not
  when the run starts) is still asked once. The run's limit
  (`max_per_run`, 100) counts courier calls, not orders looked at, so a
  silent courier's backlog never keeps another courier's cancels waiting.
- **The shipment is already being worked on** (`CarrierBusyError`: another
  cancel of the voucher holds its claim, or a creation is in flight or
  still settling). That is our own refusal, with no call to the courier, so
  it is **not an answer**: nothing is recorded, no note is written and the
  flag stays. The order the caller gets back has no `shipment_cancel` yet,
  and the API response is the same without it. The admin "Cancel selected
  orders" action says so in an informational message, with the longest the
  cancel waits for the sweep (`shipment_cancel_wait_minutes`: the sweep's
  age threshold plus `ORDER_SHIPMENT_CANCEL_SWEEP_EVERY_MINUTES`, the time
  between two runs).
  The call that is running records what the courier says, or the sweep
  asks again on a later run, once the claim is gone (ACS's
  `cancel_started_at` and both mint claims end after 300 s, a BoxNow
  creation settles after `BOXNOW_CREATION_SETTLE_SECONDS`). A BoxNow
  creation in flight or of uncertain outcome is also finished by its own
  task and sweep ([§5.2](shipping-boxnow.md)), after which the cancel here
  is a no-op that records `dispatched: true`. Before, the busy refusal was
  recorded as the courier's error, with a staff note, even when the other
  cancel then succeeded.
- **The worker stops between the commit and the courier** (a deploy, an
  out-of-memory kill), or the answer cannot be written: the order is
  CANCELED and still carries the flag.
  `order.tasks.finish_pending_shipment_cancels` (every 15 minutes through
  `tenant.tasks.fanout_finish_pending_shipment_cancels`, suspended stores
  included) takes every CANCELED order with the flag whose cancel is older
  than `ORDER_SHIPMENT_CANCEL_SWEEP_AFTER_SECONDS` (env, default 600) and
  runs the same `cancel_attached_shipment` (which also asks again for a
  courier that gave no answer, above). Without the sweep a worker that
  stops between the commit and the courier call would leave a canceled,
  refunded order with a live voucher.
- **The sweep and a slow first attempt overlap, or two runs of the
  sweep do.** The sweep takes no lock of its own, because every overlap
  ends right without one: while the other cancel is in flight the second
  is refused as busy (ACS's `cancel_started_at` claim), which records
  nothing; BoxNow has no cancel claim, so both may call it, and BoxNow
  ignores a cancel of a canceled parcel; once the shipment is CANCELED a
  cancel is a no-op; and only the first answer is recorded (one history
  note). An advisory lock would add a way to get stuck and remove no case.
- **An answer with the flag still beside it** (a writer that put back a
  copy of the metadata loaded before the answer): the next run removes the
  flag without asking the courier again.
- **A tracking sync runs at the same time.** It locks the order before the
  shipment ([§5](shipping.md)); the cancel holds the order alone, and the
  courier step holds the shipment alone. Nobody waits on someone who waits
  on them.

`tests/integration/order/test_cancel_courier_outside_locks.py` looks at the
database from a second connection while the courier is being asked.

**`canBeCanceled`** (order list and detail) is
`Order.can_be_canceled_by_customer`: the status rule (`Order.can_be_canceled`)
AND `ShippingService.can_cancel_shipment(order)`. The second half reads local
rows only, never the carrier: `AcsVoucherRepairs.can_cancel_voucher` (false once the
voucher is on a pickup list, `AcsShipment.pickup_list`) and
`BoxNowCancellation.can_cancel_shipment` (false once a parcel with a `parcel_id` is
past `NEW`). These are the exact guards the carriers apply before they call the
courier, so the flag and the cancel cannot drift;
`ShippingCarrierInterface.can_cancel_shipment` defaults to `True` for a carrier
with no cancel rule. A `True` is not a promise — the cancel request still asks
the courier. `Order.can_be_canceled` (status only) stays the rule for staff and
system cancels. The order list has no `canBeCanceled` filter: a status-only
filter beside a carrier-aware field would list orders whose own flag says no.
`OrderQuerySet.for_list()` selects `acs_shipment` / `boxnow_shipment` so the
list reads the flag without a query per order.
