# Agent order events

How Django tells the agent gateway that an order placed by an AI agent changed. Read this before you
change order status, payment or tracking writes, the delivery retries, or the gateway's
order-event route.

Django keeps each event in a row until the gateway has it. The gateway renders the order, signs the
webhook and posts it to the platform that placed the order. It does this inside Django's call, so its
answer is the event's outcome.

## Source files

| File | What it does |
|---|---|
| `src/agent/models.py` | `AgentOrderEvent`, the row of one event |
| `src/agent/outbox.py` | records an event, sends it, decides what the answer means |
| `src/agent/signals.py` | records the "created" event |
| `src/order/signals/handlers.py` | `handle_order_post_save` records the "updated" event |
| `src/agent/tasks.py` | the first attempt, the sweep and the retention purge |
| `src/agent/admin.py` | the read-only list and **Send again now** |
| `src/settings/integrations.py`, `src/settings/schedule.py` | the settings and the beat entries |

The gateway's side is `internal/server/internalapi.go` in `grooveshop-agent-gateway`.

## Which orders and which changes

An order is an agent's when its `OrderAttribution` has `source_type = agent`. The gateway's own order
read (`/api/v1/agent/internal/order/{uuid}`) uses the same rule. Nothing is recorded while
`AGENT_GATEWAY_INTERNAL_URL` is empty.

| Event | Recorded when | Where |
|---|---|---|
| `created` | the order's attribution row is written, in the order's creation transaction | `agent.signals.record_agent_order_created` |
| `updated` | a save changes the status or payment status, or records tracking (number and carrier both set) | `order.signals.handlers.handle_order_post_save` |

"Records tracking" means a new value, or `Order.add_tracking_info` recording the same one again.

## Keep the change in a transaction

The event is written by a `post_save` receiver. It commits or rolls back with the change only when the
save runs inside a transaction: `ATOMIC_REQUESTS` is off and `Order.save` opens none.

| Change | Code that already runs in a transaction |
|---|---|
| Creation | `CheckoutService._create_order_locked`, behind `create_order_from_cart` |
| Status and tracking | `OrderLifecycleService.update_order_status` and `_cancel_order_locked`, `order.lifecycle.tracking.add_tracking_info` |
| Payment | `PaymentSettlementService.handle_payment_succeeded` and `handle_payment_failed`, `OfflineSettlementService.confirm_offline_payment` and `settle_cod_payment` |
| Provider webhooks | Stripe's `checkout.session.completed` handler, Viva's `viva_settlement.apply_event` |
| Admin | the change form |

- **Save these fields inside a transaction.** Outside one, the order commits first and the event is
  written right after, so a process killed in between loses the event.
- **Do not use `QuerySet.update()` for them.** It sends no signal, so no event is recorded.

## What the gateway receives

`POST {AGENT_GATEWAY_INTERNAL_URL}/internal/events/order-status` with the shared secret in
`X-Internal-Token`.

| Field | Value |
|---|---|
| `eventId` | the row's id (a UUIDv7). The gateway uses it as `Webhook-Id` |
| `eventType` | `created` or `updated` |
| `occurredAt` | when the row was written, inside the change's transaction, ISO 8601 in UTC. The gateway uses it as `Webhook-Timestamp` |
| `schemaName` | the store |
| `orderUuid`, `status`, `paymentStatus`, `trackingNumber` | the order as it is now |
| `agentCheckoutId` | `Order.agent_checkout` ([order creation §3.2](order/creation-repeats.md)); empty when it is NULL |

- `eventId` and `occurredAt` are the same on every attempt, so a platform can tell a retry from a new
  event.
- The order is read when the event is sent, not stored with it. The gateway renders the whole order as
  it is then, so one event carries every change made up to that moment.

## What the gateway's answer does

| Answer | What happens to the row |
|---|---|
| `2xx` | `delivered` |
| 401, 403, 404 (`agent.outbox.DEPLOYMENT_FAULTS`) | retried with backoff, `ERROR` log, the sweep run stops. The cause is the deployment: a wrong or rotating secret, or a wrong URL |
| any other `4xx` except 408 and 429 | `failed` at once |
| anything else, or no answer in time | retried |

The time limit is a total of `AGENT_ORDER_EVENT_CONNECT_TIMEOUT` plus
`AGENT_ORDER_EVENT_READ_TIMEOUT`. The gateway bounds its own answer below the read timeout.

`requests` only limits each wait for bytes, so the call runs in a daemon thread that is abandoned at
the limit. Only the status and `Retry-After` are read, never the body.

A demo reset deletes an order with its events. If it happens after an attempt claimed the row, the
attempt fails with "order deleted" and makes no call.

## Retries and order

The first attempt is queued when the change commits (`dispatch_on_commit`). Every later attempt comes
from the sweep `deliver-due-agent-order-events`, every minute, for every store.

- **One attempt at a time.** An attempt claims its row first, so a second worker skips it. A worker
  that dies mid-call leaves the row to be retried later. No transaction or
  lock is held across the call.
- **In order.** An event waits while an earlier event of the same order is `pending`. A `failed` one
  blocks nothing.
- **A manual retry wins.** It clears the claim, so an attempt still in flight writes nothing.
- **Backoff.** After failed attempt *n* the next waits
  `AGENT_ORDER_EVENT_BACKOFF_SECONDS * 2**(n-1)`, up to the cap, varied by the jitter.
- **`Retry-After`** (seconds or an HTTP date) replaces the backoff, within the minimum and cap below.
  The sweep's minute sets the real delay. Every attempt counts towards the maximum.
- **The end.** The last allowed attempt makes the row `failed`, with an `ERROR` log.
- **A run is bounded.** It takes at most `AGENT_ORDER_EVENT_SWEEP_BATCH` events and starts none after
  `AGENT_ORDER_EVENT_SWEEP_BUDGET_SECONDS`, so slow answers cannot stack runs.
- **A run stops early** when the gateway is unreachable or refuses the call (401, 403, 404), or the
  store is inactive. Every other event would get the same answer.

The gateway sends `Retry-After` for a "created" event that arrives before the gateway has stored its
link to the order.

## Suspended stores

The gateway can only resolve an active store (`GET /api/v1/tenant/resolve`), so every attempt first
reads the store's row. For a suspended store, or a schema with no store row, nothing is sent and no
attempt is spent. The events stay `pending` and go out when the store is active again.

## Settings

All come from the environment. Defaults:

| Setting | Default |
|---|---|
| `AGENT_GATEWAY_INTERNAL_URL` | empty: no events |
| `AGENT_GATEWAY_INTERNAL_SECRET` | empty; must equal the gateway's `INTERNAL_EVENTS_SECRET` |
| `AGENT_ORDER_EVENT_MAX_ATTEMPTS` | 10 |
| `AGENT_ORDER_EVENT_BACKOFF_SECONDS` | 600 |
| `AGENT_ORDER_EVENT_BACKOFF_CAP_SECONDS` | 86400 (a day) |
| `AGENT_ORDER_EVENT_BACKOFF_JITTER` | 0.1 |
| `AGENT_ORDER_EVENT_RETRY_AFTER_MIN_SECONDS` | 30 |
| `AGENT_ORDER_EVENT_RETRY_AFTER_CAP_SECONDS` | 3600 |
| `AGENT_ORDER_EVENT_CONNECT_TIMEOUT` | 3 |
| `AGENT_ORDER_EVENT_READ_TIMEOUT` | 30 |
| `AGENT_ORDER_EVENT_SWEEP_BATCH` | 100 |
| `AGENT_ORDER_EVENT_SWEEP_BUDGET_SECONDS` | 25 |
| `AGENT_ORDER_EVENT_RETENTION_DAYS` | 30 |

With the default backoff, the first and last attempts are about 2.8 days apart.

## The admin

**Audit & Logs → Agent Order Events**, for superusers. Every row is read-only and shows its attempts,
next attempt and last error.

**Send again now** resets the selected `failed` or `pending` events to `pending` with fresh attempts and
queues one attempt each.

- A `delivered` event is never sent again, even if it was delivered after you selected it.
- An event whose order is gone becomes `failed` ("order deleted") and is not queued.
- A `pending` event whose attempt is in flight can be sent twice, with the same `Webhook-Id`. The
  platform deduplicates on it.

## Retention

`purge-expired-agent-order-events` runs daily for every store, suspended ones too. It deletes
`delivered` and `failed` events that finished more than `AGENT_ORDER_EVENT_RETENTION_DAYS` ago.

- The purge never deletes a `pending` event.
- An event of any status is deleted with its order.
- A staging refresh deletes every row (`devtools.anonymise.rules`): the events are production's to send.
- The purge reads and deletes each batch in one transaction (`core.retention.delete_in_batches`), so a
  row you send again meanwhile is not lost.
