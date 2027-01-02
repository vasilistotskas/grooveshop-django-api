# Client IP and throttle identity

How the API identifies the caller of a request. Read it before you key a throttle, a limit or an audit
row on an address, or hand an address to another service.

Never read `REMOTE_ADDR`, `X-Forwarded-For` or `X-Real-IP` yourself to identify a caller. Use
`src/core/client_ip.py`. The code wins over this page.

## Which function to call

| You need | Call | It returns |
|---|---|---|
| A key for a rate limit | `rate_limit_network(client_ip_or_peer(request))` | The whole IPv4 address, or the `/64` of an IPv6 one. A throttle's `get_ident` does this already |
| A key for a dedupe or an audit row | `client_ip_or_peer(request)` | The proven visitor, else the rightmost `X-Forwarded-For` hop, else `REMOTE_ADDR` |
| An address stated as the visitor's own | `edge_client_ip(request)` | The proven visitor, else `None` |

- `edge_client_ip` never falls back to `REMOTE_ADDR`. The peer is a proxy, not the visitor.
- An address sent to a third party as the visitor's is `edge_client_ip` or nothing. One example is
  `client_ip_address` of a Meta Conversions API event (`src/meta_capi/request_context.py`).
- The order's Meta context is set the same way: `meta_context_from`
  (`src/order/views/order/create.py`) drops the value in the request body.

## Why the headers cannot be read directly

Traefik can vouch only for its TCP peer. It appends that address as the rightmost `X-Forwarded-For` hop.

- For proxied traffic the peer is a Cloudflare edge node. The Traefik Service runs with
  `externalTrafficPolicy: Local`, so the peer is never an in-cluster SNAT address.
- Many visitors share one edge node. An anonymous throttle keyed on it is one budget for all of them, so
  one client could lock every guest out of checkout.
- `CF-Connecting-IP` and `X-Real-IP` can be chosen by the caller. The origin also answers on its node
  IPs, and on the SSR path Nuxt fills `X-Real-IP` from the caller's own `CF-Connecting-IP`.

## How a visitor is proven

A Cloudflare Transform Rule in each of our zones adds the `X-Origin-Verify` secret to every request.
`edge_client_ip` believes `CF-Connecting-IP`, then `X-Real-IP`, **only** when the request carries it.
Without the secret, or when it does not match, callers fall back to the peer.

The secret lives in two separate Cloudflare accounts. The operator side is in
`grooveshop-infrastructure/docs/edge-trust-boundary.md`.

`edge_client_ip` is named for where its proof comes from. Never put `trusted` or `secret` in such a
name: CodeQL treats the function as a source of secrets, so every log line with an address becomes a
clear-text-logging alert.

## Throttles

Every throttle is built on `src/core/api/throttling.py`, the `anon` and `user` defaults too
(`AnonIpRateThrottle`, `UserBudgetThrottle`).

- `ResilientThrottleMixin.get_ident` is `rate_limit_network(client_ip_or_peer(request))`.
- DRF's own classes key on the shared peer. No other module imports `rest_framework.throttling`
  (`tests/unit/core/test_throttle_outage.py`).

## Budgets for the agent gateway

Every buyer of an AI platform reaches the API from the platform's address. So a request carrying the
gateway's secret is budgeted on the cart or order it names, not on the address.

The rule lives in `GatewayIdentMixin` (`src/cart/throttles.py`). The cart-write, cart-quote,
order-create, payment, coupon and gift-card code budgets use it. A signed-in caller is keyed on the
account instead.

**The address is the key unless the secret verifies and the request names something that exists.**
`cart.agent_token.existing_gateway_subject` settles this once per request.

| Budgets | What is read | Key |
|---|---|---|
| Cart write and quote, order create, coupon, gift-card code | A cart token that was minted and has not expired | The cart its grant names |
| The same, without such a token | `X-Cart-Id`, naming an existing guest cart | The cart's uuid, in any spelling |
| `payment`, `payment_anon` | Only the order the route authorizes: the `pk` in the URL, when `?uuid=` is that order's uuid | A hash of that uuid |

- Never key a budget on an id that only looks valid. Cart writes (an item create, a coupon apply) create a
  cart when the named one is missing. A client inventing ids would escape the per-address limit.
- A cart route ignores `?uuid=`.
- A payment throttle never reads a cart header. Otherwise one order would get a fresh payment budget for
  each cart id sent.
- The gift-card purchase (`POST giftcard/purchase`) uses the payment throttles but has no order, so it is
  keyed on the address.
- Anything else is keyed on the address: no secret, an id that is no uuid, or one that names nothing.

Guessing coupons stays bounded: a cart is made by a cart write, which names no cart yet and is budgeted
per address (`cart_mutation`, `cart_mutation_anon`).

### Order uuid spelling

A guest order opens only with the canonical uuid string, lower case and hyphenated
(`Order.opens_for_guest`). The payment throttle reads it the same way, through `core.canonical_uuid`.

- Another spelling is keyed on the address, so a refused call cannot spend the order's budget before the
  corrected retry.
- This is the same spelling rule, not the same authorization. Only `opens_for_guest` checks the guest
  link's window (`GUEST_ORDER_ACCESS_DAYS`), so an expired link can still spend the order's budget.
- A cart id is accepted in every spelling, because the cart lookup accepts every spelling.

### Gift-card and BOX NOW budgets

- The gift-card code budget is keyed on the signed-in customer, else the gateway's cart, else the address.
  It counts only codes new to the cart ([order creation, §3.0](order/creation.md)).
- The BOX NOW nearest-locker budget (`BoxNowNearestThrottle`) has no gateway rule: the endpoint calls
  BOX NOW live, and the gateway's call names no cart.

## Source

| File | What it does |
|---|---|
| `src/core/client_ip.py` | The three functions above |
| `src/core/api/throttling.py` | Throttle bases and what each does while Redis is down |
| `src/cart/throttles.py` | `GatewayIdentMixin` and the cart budgets |
| `src/cart/agent_token.py` | `existing_gateway_subject` |
| `src/core/canonical_uuid.py` | The one spelling rule for an order uuid |
