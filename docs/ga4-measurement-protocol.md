# GA4 purchases from the server (Measurement Protocol)

Reports a paid order to Google Analytics 4 from the server, beside the
storefront's own browser tag, so a purchase is not lost to an ad blocker or a
closed tab. Source: `src/ga4_mp/` (`models.py`, `figures.py`, `signals.py`,
`tasks.py`, `services.py`, `client.py`), `src/order/serializers/order_detail.py`
(`analyticsPurchase`), `src/order/checkout/discounts.py`
(`discounted_line_gross`), `src/order/accounting/taxation.py` (`split_gross`),
`src/order/checkout/ga4_context.py` (the shopper's identity the order stores),
`src/core/order_event_log.py` (final-failure recording),
`src/order/models/order.py` (`Order.placed_settlement`, `Order.placed_offline`),
`src/tenant/credentials.py` (`tenant_ga4_api_secret`, `tenant_ga_tracking_id`),
`src/tenant/tasks.py` and `src/settings/schedule.py`. The code wins over this
page.

## The protocol, as Google's documentation states it

(<https://developers.google.com/analytics/devguides/collection/protocol/ga4/reference>,
`.../sending-events`, `.../validating-events`, and
<https://support.google.com/analytics/answer/16391665>)

- `POST https://region1.google-analytics.com/mp/collect?measurement_id=<G-…>&api_secret=<secret>`:
  the EU endpoint. The validation endpoint is `/debug/mp/collect` on the same
  host.
- Body: `client_id` (the id of the shopper's own GA tag), optional `consent`
  (`ad_user_data`, `ad_personalization`: `GRANTED` or `DENIED`), optional
  `timestamp_micros`, and `events` (up to 25 per request, up to 25 params per
  event, a value of up to 100 characters, a body under 130 kB).
- `session_id` is "a positive number that identifies the user session"
  (`^\d+$`); Google asks for it and for `engagement_time_msec` so that the
  event counts toward the session's engagement. Every example on the "Send
  events" page uses `engagement_time_msec` 100.
- "Events can be backdated up to 72 hours": an older `timestamp_micros` is
  not accepted.
- Google answers **2xx whenever it received the request, even for a payload
  it cannot use**. For a non-2xx it says to correct the request and "don't
  retry the same request".
- A `purchase` whose `transaction_id` Google already has is dropped (the
  earlier timestamp wins), across the browser tag and the Measurement
  Protocol.

## What is sent, and when

One `purchase` per order, at the moment the storefront's own tag reports it
(`ga4_mp.signals`):

- an order placed to be paid online, on `order.signals.order_paid` (the
  provider's webhook, seconds after checkout, or staff);
- an order placed to be paid offline (cash on delivery, bank transfer,
  in-store), on
  `order.signals.order_created`: the success page reports it when it is placed,
  while the courier's remittance, which sends `order_paid`, can come days
  later. Google documents no window for deduplicating a tag's and a server's
  `purchase` of one `transaction_id`, so the two are sent at the same time,
  and `_on_order_paid` ignores an order placed offline altogether via
  `Order.placed_offline` (shared with `_on_order_created`,
  `google_ads_dm.signals` and `meta_capi.signals`) so switching reporting on
  between placement and remittance cannot send the order with the remittance
  time.

"Placed" is what the order's pay way settled as when the order was inserted
(`Order.placed_settlement`, never edited), not its pay way when the event
fires: an unpaid online order that staff switch to bank transfer is still
reported on `order_paid` once its payment is confirmed, and an order placed
offline and later switched to an online pay way is not reported a second time.
Orders that existed when the column was added got their pay way's settlement of
that day (`order` 0125); one the previous release placed while this release
rolled out holds `online`, the column's default, which is harmless: that release
sent a cash-on-delivery order's purchase itself when it was placed, and the
event log turns a second send into a no-op (only a store that switched
reporting on between that placement and the remittance, so that no row was
written, would send it with the remittance time: the case the rule above
exists for, within one rollout).

The moment is fixed there and travels with the task (`purchased_at_micros`), so
a retry or a redelivered copy reports the same `timestamp_micros`.

One function (`ga4_mp.figures.purchase_figures`) computes the purchase figures
for both the Measurement Protocol payload and the order detail API's read-only
`analyticsPurchase` field (`GET /api/v1/order/uuid/<uuid>`,
`OrderDetailSerializer` in `src/order/serializers/order_detail.py`), so the
browser tag and the server always report the same numbers. When an order's line
discount snapshots do not add up (`discounted_line_gross` raises
`DiscountSnapshotMismatch`),
`analyticsPurchase` is `null` (logged at ERROR with the order id) and the
server task marks the `Ga4MpEventLog` row `FAILED` without retrying.

| Field | Value |
|---|---|
| `client_id` | `order.metadata['ga4']['client_id']`, the id the storefront's tag holds, sent at order creation. |
| `consent` | `ad_user_data` and `ad_personalization` of the same context, as `GRANTED` / `DENIED`. |
| `timestamp_micros` | the moment above. |
| `transaction_id` | the order's id: what the storefront's tag reports on the success page (`useCheckoutSuccess`), so Google deduplicates the two. |
| `currency`, `value` | the items' currency and the sum of `price * quantity` across `items` (to the cent), as Google's `purchase` reference asks: no `shipping` or `tax` included. Both the server payload and `analyticsPurchase` report the same figure. |
| `shipping` | the net of the order's `SHIPPING` VAT lines (`Order.shipping_net`), 0 when it has none; `analyticsPurchase.shipping` on the order detail. |
| `tax` | the sum of the order's VAT lines, goods, shipping and payment fee (`Order.vat_total`; `pricingBreakdown.vatTotal` and `analyticsPurchase.tax` on the order detail). |
| `items` | one per order line: `item_id` (the product's id as a string), `item_name` (the name the line was sold under, cut to 100 characters), `quantity`, `price` (net of VAT and after the line's snapshotted `discount_allocation`, via `discounted_line_gross` and `split_gross` at `item.vat_rate`, divided by `quantity` and rounded half-up to the cent), and `discount` (the undiscounted unit net minus `price`, omitted when zero). |
| `session_id` | the context's, only when the tag had one. **Never invented**: an order whose tag had no session sends none. |
| `engagement_time_msec` | 100. |

Every figure is net of VAT and all VAT is in `tax`. The payment-method fee is
neither goods nor shipping and GA4 has no parameter for it: its net is not
reported, its VAT is inside `tax`.

## When nothing is sent

| Case | What is recorded |
|---|---|
| The store setting `GA4_MEASUREMENT_PROTOCOL_ENABLED` is off, the store has no measurement ID (`Tenant.ga_tracking_id`, which accepts only GA4 `G-` ids), no API secret (`Tenant.ga4_api_secret`), or the store is suspended | Nothing but an INFO log line: a store that has not opted in would otherwise get a row per paid order. |
| The order has no `ga4` context (the shopper did not accept analytics cookies) | A `Ga4MpEventLog` row, `SKIPPED`, reason `no_context`. |
| The order was paid more than `GA4_MP_MAX_EVENT_AGE_HOURS` (72) before the send | A row, `SKIPPED`, reason `too_old`. |

The context is validated and stored at order creation and is personal data
(`Order.PERSONAL_METADATA`, exported and erased with the buyer).

## Retry, idempotency, the log

`Ga4MpEventLog` holds one row per order. The task claims it under an advisory
lock on the order, and a row whose status is not `PENDING` ends the task:
a second `order_paid`, a redelivered message and the sweep's copy of a lost
publish (`docs/deferred-dispatch.md`) send nothing.

- **Retried only when no HTTP answer came back** (a connection error or a
  timeout), or on a transient database error before the send
  (`core.retry.TRANSIENT_DB_ERRORS`; a retry after a send whose save failed
  sends again, which Google drops by `transaction_id`): the row stays
  `PENDING`, with the backoff of `meta_capi`
  (`retry_backoff=10`, at most 600 s, jitter, `max_retries=5`). The last
  attempt marks the row `FAILED`. When the send runs out of retries (or fails
  on a non-retried error), `OrderEventSenderTask.on_failure`
  (`src/core/order_event_log.py`) queues
  `core.order_event_log.mark_order_event_log_failed` in the store's schema to
  move a still-`PENDING` row to `FAILED` with the exception's text; that task
  retries `TRANSIENT_DB_ERRORS` with backoff so it outlasts a database outage
  and leaves `SENT`, `SKIPPED` and already-`FAILED` rows untouched. There is no
  time-window sweep, so a delayed retry is never cut short. Only an attempt
  that held the order's send lock (`holding_send_lock`) fails the row: one
  that failed before taking it (its wait for another copy ran out, as
  `LockWaitRanOut`, or the database failed first) never does, even on its
  last attempt, since the holder may still be retrying. So when the database
  fails before the lock on the very last attempt, the row stays `PENDING`.
- **Any HTTP answer ends the task.** 2xx is `SENT` (received, which is not
  the same as accepted: see the debug endpoint below); any other status is
  `FAILED` with its `http_status`, logged at ERROR, never retried.
- The request's URL holds the store's API secret, so no error, log line or
  row carries a `requests` message (which quotes the URL), and the `urllib3`
  logger, which writes each request line at DEBUG, is held at WARNING
  (`src/settings/logging.py`).
- The row's `payload` is the body without `client_id` and `session_id`. Rows
  are purged after `GA4_MP_EVENT_LOG_RETENTION_DAYS` (90) by the daily
  `purge-expired-ga4-mp-event-logs` entry. The setting cannot be shorter than
  `DEFERRED_DISPATCH_RETENTION_DAYS` (a system check error, `ga4_mp.E001`): a
  purged `SENT` row would let a replayed copy send the purchase again. Each
  store keeps its own log: open that store's admin, System, Audit & Logs, GA4
  Event Log (superusers only).

Settings (`src/settings/integrations.py`): `GA4_MP_ENDPOINT`,
`GA4_MP_TIMEOUT_SECONDS`, `GA4_MP_MAX_EVENT_AGE_HOURS`,
`GA4_MP_EVENT_LOG_RETENTION_DAYS`.

## Turning it on for a store

1. In Google Analytics: Admin → Data streams → the web stream → Measurement
   Protocol API secrets → Create. Copy the secret.
2. In the store's admin, on the tenant's Marketing tab, paste it into the GA4
   Measurement Protocol API secret field (beside the Google Analytics
   Tracking ID, which must be the stream's `G-…` id). The secret is stored
   encrypted and never sent to a storefront (`docs/secret-encryption.md`).
3. Switch `GA4_MEASUREMENT_PROTOCOL_ENABLED` on in the store's settings.

The browser tag is independent of all three.

## Checking a payload by hand

`/debug/mp/collect` takes the same request as `/mp/collect` and answers
`validationMessages` instead of recording anything (the collection endpoint
answers 2xx whatever the payload). Take a row's `payload`, add a `client_id`,
and post it:

```bash
curl -X POST \
  'https://region1.google-analytics.com/debug/mp/collect?measurement_id=G-XXXXXXXXXX&api_secret=SECRET' \
  -H 'Content-Type: application/json' \
  -d '{"client_id": "1234567890.1234567890", "events": [{"name": "purchase", "params": {…}}]}'
```

An empty `validationMessages` means the payload is valid.
