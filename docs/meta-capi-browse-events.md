# ViewContent and AddToCart from the server (Meta Conversions API)

Reports a product view and an add to cart to Meta from the server, beside the
storefront's own pixel, so a shopper whose browser blocks the pixel is still
counted. Meta counts the two once, by their shared `event_id`. Source:
`src/meta_capi/` (`browse.py`, `request_context.py`, `views.py`, `tasks.py`,
`services.py`), `src/cart/views/item.py` and `src/tenant/internal.py`
(`is_storefront_caller`). The code wins over this page.

PageView is not sent from the server.

## Who is reported

Nothing is queued unless all of these hold. The request itself succeeds either
way (the view answers `202`, the cart write is unaffected).

1. **The storefront's server sent it**: `X-Internal-Token` carries
   `NUXT_CACHE_PURGE_TOKEN`, the secret the API and the storefront already share.
   `X-Origin-Verify` cannot say this, because Cloudflare stamps it on every
   visitor's own request too, so without the token anyone could post events into
   a store's ad account.
2. **The visitor allowed advertising**: `X-Consent-Ads: granted`. Any other
   value, or none, is a no.
3. **The browser's event id is there**: `X-Meta-Event-Id`, a UUID with or without
   hyphens, passed on exactly as sent. Without it Meta could not pair the two
   events and would count two.
4. **The store can send**: `META_CAPI_ENABLED`, a pixel id, a Conversions API
   token, and not suspended.

## Request headers

| Header | Value |
|---|---|
| `X-Internal-Token` | the shared secret |
| `X-Consent-Ads` | `granted` |
| `X-Meta-Event-Id` | the id the pixel call used as `eventID` |
| `X-Meta-Fbp`, `X-Meta-Fbc` | the `_fbp` and `_fbc` cookies, when present |
| `User-Agent` | the visitor's |
| `X-Real-IP`, `X-Origin-Verify` | the visitor's address and the edge's proof; without the proof no address is sent |
| `X-Language` | picks the product page's URL and name |

The same headers serve both paths, and, all but the event id, the request that makes
a customer's account (`CompleteRegistration`): the one that enters the code of a
sign-up, or a provider's sign-in where the provider vouches for the address. Consent
is read there and not on the sign-up's form, because it can be withdrawn between the
two. The event's id is Django's: the answer that signs the new customer in carries it
as `meta.signed_up_event_id` beside `meta.signed_up` (`src/meta_capi/signals.py`,
`src/user/signup.py`), and the pixel sends its own event under it. Without consent, or
in a store that cannot send, there is no server event and no id.

## The two paths

- **ViewContent**: `POST /api/v1/meta-capi/view-content` with
  `{"productId": 12}`. An unknown or inactive product is a `400`. Budget: 60 a
  minute per visitor (`meta_view_content`).
- **AddToCart**: no request of its own. `POST /api/v1/cart/item` (the units
  added) and `PUT` or `PATCH /api/v1/cart/item/<id>` (the units gained, when the
  quantity goes up) carry the headers above. The cart's own budgets apply.
  `POST /api/v1/order/<id>/reorder` and `PUT /api/v1/cart/item` (the whole list)
  report nothing from the server: a request carries one event id, for one
  product.

## What is sent

Price and currency come from the database, never from the request: the price the
product page shows (`effective_price`, else `final_price`), so a wholesale
buyer's own price is not reported. `custom_data` holds `currency`, `value` (price
times quantity), `content_type` `product`, `content_ids`, `content_name` and
`contents`. `user_data` holds only the address, user agent, `fbp` and `fbc`: no
account field, signed in or not.

## Cost and storage

Per event: one message on the `celery` queue, one task, a few queries, one call
to Meta and one `MetaCapiEventLog` row, kept
`META_CAPI_EVENT_LOG_RETENTION_DAYS` days and swept with the other events'. The
event id is unique in that table, so a repeat is not sent again. The event is
dated when the request arrived, not when the task runs.

Each task also opens a database session of its own for the store's task lock
(`tenant.celery.holding_store`), and a call to Meta may take
`META_CAPI_TIMEOUT_SECONDS` on each of its three attempts. These tasks share
the `celery` queue, and its worker slots, with the order emails: a slow Meta
delays them when views are many. A queue of their own, with a worker to consume
it, is the answer if that shows; it is a deployment change, not a setting.

## When Meta fails

A timeout, a `5xx` or a `429` is retried twice. A view raises one event, so a
revoked token or a Meta outage would otherwise page once per view: neither a
refusal nor the last failed attempt fails the task or logs an `ERROR`. Each
writes its error on the event log row, and one `WARNING` a minute per worker
process says events are not being sent.

The visitor's address, user agent and click ids are in the queued message's body
and nowhere else:

- the log row's payload has them stripped, and names no user or order;
- a broker outage drops the event (`tenant.celery.publish_or_drop`) instead of
  keeping it as a `DeferredDispatch`;
- the task stores no failure row (`store_errors_even_if_ignored=False`);
- those arguments are masked (`sensitive_kwargs`) in a failure log and in the
  message's `kwargsrepr`, which Celery's task events carry to Flower;
- no text of an SDK or connection error is logged or stored: it quotes the
  whole request, and its URL holds the access token
  (`src/meta_capi/client.py`).

The signup event's task masks the same four values and stores no failure row.
Unlike a view, a signup is kept as a `DeferredDispatch` when the broker is
down, and its log row names the account.
