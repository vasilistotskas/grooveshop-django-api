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

The same headers serve both paths, and the signup request
(`CompleteRegistration`).

## The two paths

- **ViewContent**: `POST /api/v1/meta-capi/view-content` with
  `{"productId": 12}`. An unknown or inactive product is a `400`. Budget: 60 a
  minute per visitor (`meta_view_content`).
- **AddToCart**: no request of its own. `POST /api/v1/cart/item` (the units
  added) and `PUT` or `PATCH /api/v1/cart/item/&lt;id&gt;` (the units gained, when the
  quantity goes up) carry the headers above. The cart's own budgets apply.
  `POST /api/v1/order/&lt;id&gt;/reorder` reports nothing from the server.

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
event id is unique in that table, so a repeat is not sent again.

The visitor's address, user agent and click ids are in the queued message and
nowhere else:

- the log row's payload has them stripped, and names no user or order;
- a broker outage drops the event (`tenant.celery.publish_or_drop`) instead of
  keeping it as a `DeferredDispatch`;
- the task stores no failure row (`store_errors_even_if_ignored=False`) and its
  failure log masks those arguments (`sensitive_kwargs`). The event log row
  holds the error.
