# Cart agent token

A short-lived token that lets the storefront's shopping assistant act on a signed-in shopper's cart.
Read this before you change the cart views, `CartService`, or what the agent gateway may do with a
cart.

The agent gateway calls this API anonymously. An anonymous caller reaches a guest cart by
`X-Cart-Id`, but never a signed-in shopper's cart: the lookup matches guest carts only. The call
would land in a new guest cart and report success. The token is a credential for exactly one
signed-in cart.

| File | What it does |
|---|---|
| `src/cart/agent_token.py` | mints, stores, resolves and refuses the token |
| `src/cart/services.py` | `CartService` reads the token; `cart_item_pairs` for the shipping reads |
| `src/cart/views/cart.py` | the `agent_token` route and `_CART_TOKEN_ACTIONS` |
| `src/core/api/tokens.py` | `is_auth_token_live`: is the login behind the token still valid |

## Getting a token

`POST /api/v1/cart/agent-token`, no body, signed in with a Knox token:

```json
{ "token": "…", "expiresIn": 1800 }
```

- The token is bound to the caller's own cart, created if there is none, and to the Knox login that
  minted it. A session-only or forced login has no Knox token and gets 403.
- `expiresIn` is `CART_AGENT_TOKEN_TTL_SECONDS`. The storefront takes one token per conversation and
  mints a new one when a call answers 401.
- Throttled by the `cart_agent_token` scope, which refuses when the throttle itself cannot run.

The gateway sends it back as `X-Cart-Token`.

## What the token may do

| Route | Allowed |
|---|---|
| `GET /cart`, `GET /cart/coupons`, `POST`/`DELETE /cart/coupon` | yes |
| `GET`/`POST`/`PUT /cart/item`, `GET`/`PUT`/`PATCH`/`DELETE /cart/item/<id>` | yes |
| `POST /cart/quote` | yes, at the cart owner's prices. With `loyaltyPointsToRedeem` it is a 400 `loyalty_requires_authentication` |
| `GET /shipping/options`, `POST /shipping/boxnow/lockers/nearest` | yes. They read the cart to tell whether it fits a carrier's parcels |
| `POST /giftcard/check` | yes. The balance includes what the cart's own unpaid orders hold, since its next checkout replaces them |
| `POST /order/lookup` | yes: the owner's own order by number, without the email ([order lookup](order/overview.md#opening-an-order-by-its-number)) |
| Everything else that reads the cart, including `PUT`/`PATCH`/`DELETE /cart`, `POST /cart/claim`, stock reservation and order creation | **403** `cart_token_not_permitted` |

The token is not an authentication class. The request stays anonymous, so no other endpoint, profile
and orders included, treats the header as a login.

**To let a new route accept the token**, add its action to `_CART_TOKEN_ACTIONS`, or pass
`accepts_cart_token=True` to `CartService`. The default is `False`. Read `X-Cart-Token` through
`CartService` only.

## Refusals

An unknown, expired or revoked token answers **401**. It is never replaced by a guest cart. The body
is the usual `detail` and `code` ([error contract](error-contract.md)), with `cart_token_invalid`.

Every use checks that:

- the token is still in the cache, so not past its lifetime;
- the Knox token that minted it exists, has not expired, is within `KNOX_ABSOLUTE_MAX_AGE`, and its
  login session still exists, so logging out revokes it;
- the store still has customer accounts on (`CUSTOMER_ACCOUNTS_ENABLED`);
- the cart still exists, still belongs to that user, and the user is active.

## Rules

- **The token is stored hashed.** The tenant cache holds `cart:agent-token:<sha256(token)>` with the cart
  id, user id and Knox digest. Keys are per store, so a token from one store is unknown on another. The raw token is
  never stored or logged, and the throttle keys on the hash.
- **The token wins over `X-Cart-Id`**, which is ignored when both are sent.
- **Prices and coupons follow the cart's owner** (`CartService.owner`), not `request.user`. A wholesale
  buyer sees wholesale prices although the request is anonymous.
- **The token never reads the owner's points.** A quote with points is refused before anything is
  priced, even when the caller is signed in as someone else. A "too many points" refusal states the
  balance, and the token's holder is not the owner.
- **Attribution is optional.** `POST` and `PUT /cart/item` record the cart's first touch from an
  `attribution` object ([acquisition source](order/creation-records.md), section 3.4). The gateway
  sends none, so a cart it fills first records `direct`.
