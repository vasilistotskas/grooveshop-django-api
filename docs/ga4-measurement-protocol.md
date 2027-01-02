# GA4 purchases from the server (Measurement Protocol)

Django reports a paid order to Google Analytics 4 from the server, beside the storefront's browser tag, so a
purchase is not lost to an ad blocker or a closed tab. Read this before you change what is sent, when, or how
a failed send is retried.

| File | What it does |
|---|---|
| `src/ga4_mp/signals.py`, `tasks.py` | When to send, and the send |
| `src/ga4_mp/figures.py` | The purchase figures |
| `src/ga4_mp/services.py`, `client.py`, `models.py` | Gates, payload, HTTP call, `Ga4MpEventLog` |
| `src/order/serializers/order_detail.py` | `analyticsPurchase` |
| `src/order/checkout/ga4_context.py` | The shopper's identity stored on the order |
| `src/order/checkout/discounts.py`, `src/order/accounting/taxation.py` | `discounted_line_gross`, `split_gross` |
| `src/core/order_event_log.py` | The status rules of an event log, shared with Google Ads |
| `src/tenant/credentials.py` | The store's measurement ID and API secret |

## Turn it on for a store

1. In Google Analytics: Admin, Data streams, the web stream, Measurement Protocol API secrets, Create. Copy the
   secret.
2. In the store's admin, on the tenant's Marketing tab, paste it into the GA4 Measurement Protocol API secret
   field. The Google Analytics Tracking ID beside it must be the stream's `G-…` id. The secret is stored
   encrypted and never sent to a storefront ([secret-encryption.md](secret-encryption.md)).
3. Switch on `GA4_MEASUREMENT_PROTOCOL_ENABLED` in the store's settings.

The browser tag works independently of all three.

## When a purchase is sent

One `purchase` per order, at the moment the storefront's own tag reports it:

| The order was placed to be paid | Sent on |
|---|---|
| Online | `order_paid`: the provider's webhook, seconds after checkout, or staff |
| Offline (cash on delivery, bank transfer, in store) | `order_created`, because the success page reports it then. The courier's remittance, which sends `order_paid`, can come days later |

Google documents no window for deduplicating a tag's and a server's `purchase` of one `transaction_id`, so the
two are sent at the same time. An order placed offline is ignored on `order_paid` (`Order.placed_offline`,
shared with `google_ads_dm.signals` and `meta_capi.signals`), so switching reporting on between placement
and remittance cannot send it with the remittance time.

"Placed" is what the order's pay way settled as when the order was inserted (`Order.placed_settlement`, never
edited), not its pay way when the event fires. So an unpaid online order that staff switch to bank transfer is
still reported on `order_paid`, and an offline order switched to an online pay way is not reported twice.

The moment is fixed when the task is queued and travels with it (`purchased_at_micros`), so a retry or a
redelivered copy reports the same `timestamp_micros`.

## What is sent

`ga4_mp.figures.purchase_figures` computes the figures for both the server payload and the read-only
`analyticsPurchase` field of `GET /api/v1/order/uuid/<uuid>`, so the browser tag and the server report the
same numbers. Every figure is net of VAT and all VAT is in `tax`.

| Field | Value |
|---|---|
| `client_id` | `order.metadata['ga4']['client_id']`, the id the storefront's tag holds, sent at order creation |
| `consent` | `ad_user_data` and `ad_personalization` of the same context, `GRANTED` or `DENIED` |
| `timestamp_micros` | The moment above |
| `transaction_id` | The order's id, which the tag also reports on the success page (`useCheckoutSuccess`), so Google deduplicates |
| `currency`, `value` | The items' currency and the sum of `price * quantity`, to the cent, with no shipping or tax |
| `shipping` | The net of the order's `SHIPPING` VAT lines (`Order.shipping_net`), 0 when none |
| `tax` | The sum of the order's VAT lines: goods, shipping and payment fee (`Order.vat_total`, also `pricingBreakdown.vatTotal` on the order detail) |
| `items` | One per order line (below) |
| `session_id` | The context's, only when the tag had one. **Never invented** |
| `engagement_time_msec` | 100 |

An item has `item_id` (the product's id as a string), `item_name` (the name the line was sold under, cut to
100 characters), `quantity`, `price` and `discount`. `price` is net of VAT after the line's snapshotted
`discount_allocation` (`split_gross` at the line's `vat_rate`), divided by `quantity` and rounded half-up to the
cent. `discount` is the undiscounted
unit net minus `price`, and is left out when zero.

The payment-method fee is neither goods nor shipping and GA4 has no parameter for it: its net is not
reported, and its VAT is inside `tax`.

When an order's line discount snapshots do not add up (`DiscountSnapshotMismatch`), `analyticsPurchase` is
`null` (logged at ERROR with the order id) and the server marks the row `FAILED` without retrying.

## When nothing is sent

| Case | What is recorded |
|---|---|
| `GA4_MEASUREMENT_PROTOCOL_ENABLED` is off, the store has no measurement ID (`Tenant.ga_tracking_id`, only `G-` ids) or no API secret, or it is suspended | Only an INFO log line, or a store that never opted in would get a row per paid order |
| The order has no `ga4` context, because the shopper did not accept analytics cookies | A `SKIPPED` row, reason `no_context` |
| The order was paid more than `GA4_MP_MAX_EVENT_AGE_HOURS` (72) before the send | A `SKIPPED` row, reason `too_old` |

The context is validated and stored at order creation. It is personal data (`Order.PERSONAL_METADATA`,
exported and erased with the buyer).

## Retry and the log

`Ga4MpEventLog` holds one row per order. The task claims it under an advisory lock on the order, and a row
that is not `PENDING` ends the task. So a second `order_paid`, a redelivered message and the sweep's copy of a
lost publish ([deferred-dispatch.md](deferred-dispatch.md)) send nothing.

| What happens | Result |
|---|---|
| Any HTTP answer | Ends the task: 2xx is `SENT` (received, not necessarily accepted), any other status is `FAILED` with `http_status`, logged at ERROR |
| No answer (connection error or timeout) | Retried, up to 5 times, backoff 10 s to 600 s with jitter. The last attempt marks the row `FAILED` |
| A transient database error before the send | Retried the same way |
| A save fails after a send | The retry sends again, and Google drops it by `transaction_id` |

When a send runs out of retries, or fails on an error that is not retried, `OrderEventSenderTask.on_failure`
queues `mark_order_event_log_failed`, which moves a still-`PENDING` row to `FAILED`. There is no time-window
sweep, so a delayed retry is never cut short. Only an attempt that held the send lock fails the row, because another copy holding the lock may still be
retrying. So when a wait for the lock runs out (`LockWaitRanOut`) or the database fails before the lock on the
very last attempt, the row stays `PENDING`; the module docstring of `src/core/order_event_log.py` lists the
other such cases.

- The request URL holds the store's API secret. So no error, log line or row carries a `requests` message,
  which quotes the URL, and the `urllib3` logger is held at WARNING (`src/settings/logging.py`).
- The row's `payload` is the body without `client_id` and `session_id`.
- Rows are purged after `GA4_MP_EVENT_LOG_RETENTION_DAYS` (90) by `purge-expired-ga4-mp-event-logs`. It cannot
  be shorter than `DEFERRED_DISPATCH_RETENTION_DAYS` (system check `ga4_mp.E001`), or a replayed copy would send
  the purchase again.
- Each store keeps its own log: in that store's admin, System, Audit & Logs, GA4 Event Log (superusers only).

Settings (`src/settings/integrations.py`): `GA4_MP_ENDPOINT`, `GA4_MP_TIMEOUT_SECONDS`,
`GA4_MP_MAX_EVENT_AGE_HOURS`, `GA4_MP_EVENT_LOG_RETENTION_DAYS`.

## Check a payload by hand

The collection endpoint answers 2xx whatever the payload. `/debug/mp/collect` takes the same request and
answers `validationMessages` instead of recording. Take a row's `payload`, add a `client_id` and post it:

```bash
curl -X POST \
  'https://region1.google-analytics.com/debug/mp/collect?measurement_id=G-XXXXXXXXXX&api_secret=SECRET' \
  -H 'Content-Type: application/json' \
  -d '{"client_id": "1234567890.1234567890", "events": [{"name": "purchase", "params": {…}}]}'
```

An empty `validationMessages` means the payload is valid.

## The protocol

From Google's [reference](https://developers.google.com/analytics/devguides/collection/protocol/ga4/reference),
[sending events](https://developers.google.com/analytics/devguides/collection/protocol/ga4/sending-events),
[validating events](https://developers.google.com/analytics/devguides/collection/protocol/ga4/validating-events)
and [this answer](https://support.google.com/analytics/answer/16391665):

- `POST https://region1.google-analytics.com/mp/collect?measurement_id=<G-…>&api_secret=<secret>` is the EU
  endpoint.
- The body is `client_id`, optional `consent` and `timestamp_micros`, and `events`: up to 25 per request, up
  to 25 params per event, values up to 100 characters, under 130 kB.
- `session_id` is a positive number that identifies the session (`^\d+$`). Google asks for it and for
  `engagement_time_msec` so the event counts toward the session's engagement.
- Events can be backdated up to 72 hours.
- Google answers 2xx whenever it received the request, even for a payload it cannot use. For a non-2xx it says
  to correct the request and not retry the same one.
- A `purchase` whose `transaction_id` Google already has is dropped (the earlier timestamp wins), across the
  tag and the Measurement Protocol.
