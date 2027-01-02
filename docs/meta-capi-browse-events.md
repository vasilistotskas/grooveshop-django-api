# ViewContent and AddToCart from the server (Meta Conversions API)

Django reports a product view and an add to cart to Meta, beside the storefront's pixel, so a shopper whose
browser blocks the pixel is still counted. Meta counts the two once, by their shared `event_id`. Read this
before you change what a browse event sends or when it is sent. PageView is not sent from the server.

| File | What it does |
|---|---|
| `src/meta_capi/browse.py` | Decides whether a request may be reported, and queues it |
| `src/meta_capi/request_context.py` | Reads consent and the visitor headers |
| `src/meta_capi/views.py` | The view-content endpoint |
| `src/meta_capi/tasks.py`, `services.py` | Build and send the events |
| `src/cart/views/item.py` | Reports an add to cart |
| `src/tenant/internal.py` | `is_storefront_caller` |

## When an event is queued

All of these must hold:

1. **The storefront's server sent the request.** `X-Internal-Token` carries `NUXT_CACHE_PURGE_TOKEN`, the
   secret the API and the storefront share. `X-Origin-Verify` cannot say this, because Cloudflare stamps it
   on every visitor's request too, so anyone could post events into a store's ad account.
2. **The visitor allowed advertising:** `X-Consent-Ads: granted`. Anything else, or nothing, is a no.
3. **The browser's event id is there:** `X-Meta-Event-Id`, a UUID with or without hyphens, passed on as
   sent. Without it Meta could not pair the two events and would count two.
4. **The store can send:** `META_CAPI_ENABLED`, a pixel id, a Conversions API token, and not suspended.

When one is missing, nothing is queued. The cart write is unaffected, and the view endpoint still answers
`202`. The one exception is the view endpoint without the token: it answers `404`.

## Request headers

| Header | Value |
|---|---|
| `X-Internal-Token` | The shared secret |
| `X-Consent-Ads` | `granted` |
| `X-Meta-Event-Id` | The id the pixel call used as `eventID` |
| `X-Meta-Fbp`, `X-Meta-Fbc` | The `_fbp` and `_fbc` cookies, when present |
| `User-Agent` | The visitor's |
| `X-Real-IP`, `X-Origin-Verify` | The visitor's address and the edge's proof. Without the proof no address is sent |
| `X-Language` | Picks the product page's URL and name |

## The two events

| Event | Requests | Notes |
|---|---|---|
| ViewContent | `POST /api/v1/meta-capi/view-content` with `{"productId": 12}` | An unknown or inactive product is a `400`. 60 a minute per visitor (`meta_view_content`) |
| AddToCart | `POST /api/v1/cart/item`, reporting the units added | No request of its own; the cart's budgets apply |
| AddToCart | `PUT` or `PATCH /api/v1/cart/item/<id>`, reporting the units gained when the quantity goes up | The same |

`POST /api/v1/order/<id>/reorder` and `PUT /api/v1/cart/item` (the whole list) report nothing, because a
request carries one event id, for one product.

## CompleteRegistration

The request that makes a customer's account carries the same headers, all but the event id: the request that
enters the sign-up code, or a provider's sign-in where the provider vouches for the address
(`src/meta_capi/signals.py`).

- Consent is read on that request, not on the sign-up form, because it can be withdrawn between the two.
- Django makes the event id. The answer that signs the new customer in carries it as
  `meta.signed_up_event_id` beside `meta.signed_up` (`src/user/signup.py`), and the pixel sends its event
  under it.
- Without consent, or in a store that cannot send, there is no server event and no id.

## What is sent

- Price and currency come from the database, never from the request: the price the product page shows
  (`effective_price`, else `final_price`). So a wholesale buyer's own price is not reported.
- `custom_data` holds `currency`, `value` (price times quantity), `content_type` `product`, `content_ids`,
  `content_name` and `contents`.
- `user_data` holds only the address, user agent, `fbp` and `fbc`. No account field, signed in or not.

## Cost and storage

- One event is one message on the `celery` queue, one task, a few queries, one call to Meta and one
  `MetaCapiEventLog` row.
- The rows are kept `META_CAPI_EVENT_LOG_RETENTION_DAYS` (90) days. The event id is unique there, so a
  repeat is not sent again.
- The event is dated when the request arrived, not when the task runs.
- Each task opens its own database session for the store's task lock (`tenant.celery.holding_store`), and
  a call to Meta may take `META_CAPI_TIMEOUT_SECONDS` on each of its three attempts.
- These tasks share the `celery` queue and its worker slots with the order emails, so a slow Meta delays
  them when views are many. If that shows, give them their own queue and worker. That is a deployment
  change, not a setting.

## When Meta fails

For a browse event, a timeout, a `5xx`, `408` or `429` is retried twice (`CompleteRegistration` retries up to
five times). A view raises one event, so a revoked token or a Meta outage would otherwise page once per view.
So for a browse event neither a refusal nor the last failed attempt fails the task or logs an `ERROR`. Each
writes its error on the event log row, and about one `WARNING` a minute per worker process says events are not
being sent.

## Where the visitor's data goes

For a browse event, the visitor's address, user agent and click ids are only in the queued message's body:

- the log row's payload has them stripped, and names no user or order;
- a broker outage drops the event (`tenant.celery.publish_or_drop`), so no `DeferredDispatch` keeps them;
- the task stores no failure row (`store_errors_even_if_ignored=False`);
- they are masked (`sensitive_kwargs`) in failure logs and in the message's `kwargsrepr`, which Celery's
  task events carry to Flower;
- no text of an SDK or connection error is logged or stored, because it quotes the whole request and its URL
  holds the access token (`src/meta_capi/client.py`).

The sign-up event's task masks the same four values and stores no failure row. It differs in two ways: a
broker outage keeps it as a `DeferredDispatch`, which holds the four values, and its log row names the
account.
