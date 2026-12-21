# Order system: overview

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 1. Overview

Three orthogonal axes describe every order in the system:

| Axis | Values | Meaning |
|---|---|---|
| `Order.status` | `PENDING`, `PROCESSING`, `SHIPPED`, `DELIVERED`, `COMPLETED`, `CANCELED`, `RETURNED`, `REFUNDED` | The fulfilment state. |
| `Order.payment_status` | `PENDING`, `PROCESSING`, `COMPLETED`, `FAILED`, `REFUNDED`, `PARTIALLY_REFUNDED`, `CANCELED` | The financial state. **Decoupled from `status`** — important for COD where the parcel can be SHIPPED while payment is still PENDING. |
| `Order.pay_way.settlement` | `online`, `courier_cash`, `carrier_terminal`, `offline_transfer` | How the money changes hands. (continues under the table) |

**`Order.pay_way.settlement`.** Drives which create path runs (online → webhook
completes payment; the rest → collected later) AND which carriers may serve the
order — a carrier declares the settlements it can physically perform
(`supported_settlements`). The pay way has no online or confirmation flags:
`settlement` is the one discriminator. The order's `isOnlinePayment` is a
different field, computed from `settlement`.

Two order columns look like "the payment method" and are not
interchangeable:

- **`Order.pay_way_key`** — a snapshot of the `PayWayEnum` key the
  shopper chose, written by `Order.save()`. This is the customer-facing
  label; the storefront maps it through `payment_methods.*`. It is
  snapshotted because `pay_way` is `SET_NULL` and because renaming a
  key must not rewrite history.
- **`Order.payment_method`** — the GATEWAY that processed the charge
  (`stripe`, `viva_wallet`, `acs_cod`), written later by the
  payment-confirmation handlers and *matched on* by the Viva webhook
  and the ACS COD reconcile. Never render it to a customer.

Django-rendered surfaces (invoice PDF, merchant email, admin) use
`PayWay.display_name`, which resolves the key to a localised label. The
storefront gets the key instead and translates it itself: it owns the
payment-method labels, and a key stays stable across languages.

The admin order list's **Payment Method** column
(`OrderAdmin.payment_method_label`) is the one exception, because staff
want the PSP, not the pay-way name (Viva's seeded pay way is keyed
`CREDIT_CARD`): it shows `payment_provider_label(pay_way.provider_code)`
(`src/order/payments/payment.py`, the registry, and the provider class's `display_name`, never an
instance) and falls back to `get_pay_way_key_display()` for a method no
provider registers, such as cash on delivery. Both are in memory
(`pay_way` is `list_select_related`), so the column costs no query.

Each shipping provider (ACS, BoxNow, plus the built-in `flat_rate`
merchant delivery) is a `ShippingCarrierInterface` adapter
(`src/shipping/interfaces.py`) registered with `@register_provider` and
looked up via `get_provider(code)` by
`src/shipping/services.py::ShippingService`. The adapter pattern lets
new couriers plug in without touching the order code.

### Opening an order by its number

A guest opens their order with its uuid (`GET /order/uuid/{uuid}`), the key
the order's emails link to. A shopper asking the store's assistant knows the
order's number instead, so `POST /order/lookup` (`OrderViewSet.lookup`) takes
`orderId` with one of two proofs:

- **`email`**, the one the order was placed with (`Order.opens_by_email`):
  compared without regard to case, only for an order served as a guest's
  (`Order.served_as_guest`) and only within `GUEST_ORDER_ACCESS_DAYS`, the
  window a guest's uuid has. An account holder's order on a store with
  accounts is read signed in.
- **`X-Cart-Token`**, the signed-in shopper's cart pass
  ([`cart-agent-token.md`](../cart-agent-token.md)): opens the token owner's
  own orders without the email. An unknown, expired or revoked token is a
  401, never an anonymous lookup.

Every number and proof that open nothing answer the same
`404 order_not_found`, so the answer never tells which part was wrong. The
answer (`OrderTrackingSerializer`) is status, payment, lines, totals and
tracking only: no name, address, phone or email, and no uuid, which opens
the guest's pay and cancel routes. The number is no secret and the email
may be known to others, so the endpoint is an existence oracle with its own
budget, `order_lookup` (`OrderLookupThrottle`, per visitor whether signed in
or not, failing closed), which the withdrawal function's two public posts
share.
The agent gateway's `track_order` is its caller.

### A guest's orders join the account that verifies the address

A guest order has no account and keeps the email it was placed with. When an
account proves it owns that address, its guest orders become the account's, as
the newsletter subscriptions do (`claim_guest_subscriptions`):
`order.guest_claim.claim_guest_orders`, called through
`user.services.mailbox_proof` on allauth's `email_confirmed` (a verified
address, `src/user/signals.py`) and, for a provider's signup, whose addresses
arrive verified and are followed by no proof, by
`user.adapter.SocialAccountAdapter.save_user` (`claim_on_signup`), in the one
transaction that saves the account once the provider has answered.

- **Only a verified address.** An order holds its buyer's name, address and
  phone, so an address typed into a signup form and never confirmed attaches
  nothing. Only an order with no account moves, and only to the account that
  verified the address: an order that has an owner is never touched.
- **What the proof hands over** (`user.services.mailbox_proof`, from
  `user.signals.address_proven`). An address added to an account that already
  has a verified one brings its guest orders only when the account's own
  signed-in session added it and verifies it (adding an address in the
  account's settings); verified any other way, it attaches nothing. Until then
  it never opens that account: no reset link or sign-in code goes to it and a
  provider does not sign in through it (`opens_account`, called by the
  adapters in `user.adapter` and the code request in `user.login_code`), and a
  code sent while it could open the account counts as incorrect once the account
  has verified another address or dropped this one (the code confirmation in
  `user.login_code`). The first verified
  address of an account brings them
  always, and unless the session that verifies it also created the account,
  the account then belongs to the mailbox owner: every way in set up before
  ends (the password, provider links, authenticators, other sessions, API and
  agent tokens), and what the verifying session used or set itself (the
  password a reset link set, the provider link it signed in with) stays; a
  verification finished in a browser signed into another customer's account
  keeps nothing of this one. Every customer identity route that can verify an
  address runs in one transaction (`urls._atomic`; the provider pages and the
  provider token view, which wait on the provider, verify none), so the ending
  and the claims commit with allauth's own writes or not at all: when they
  fail, the address is still unverified and the next proof repeats them. A
  proof outside a transaction is refused, its address set back to unverified,
  and an address verified outside a request (a command) proves nothing. A reset link verifies the
  address it went to when the account has no verified address and that one
  address (`on_password_reset`). Staff, or a platform operator, marking an
  address verified in the admin attaches nothing.
- **The store's own orders.** The table is per store and the signal runs in the
  store's schema. The address is compared ASCII case aside
  (`email__same_mailbox`, `lower(email COLLATE "C")`). No index serves that
  comparison (`order_email_search_ix` is a trigram index on `email` itself):
  the query reads the guest rows through `order_user_created_ix`
  (`user IS NULL`) and filters them. It runs once per address verified.
  Soft-deleted orders move too, as the data export and the erasure read them
  (`_subject_orders`).
- **A link, nothing else.** One `UPDATE` (no `save()`, so no `post_save`) sets
  `user` and `updated_at`. It sends no email, writes no notification and earns
  no loyalty points for an order already placed. It also writes no promotion
  redemption: a usage limit per customer and "first order only" already count
  a shopper's rows by account or by email.
- **From then on it is an account holder's order** (`Order.served_as_guest` is
  false on a store with customer accounts). Its owner reads it signed in
  (`GET /user/account/{id}/orders`, `GET /order/my_orders`, the order's detail), and its
  uuid no longer opens it without a sign-in, as for any account's order: an
  email sent earlier that links `/checkout/success/{uuid}` asks for the sign-in
  once the address is verified. The lookup by number and email and the
  withdrawal by number and email stop finding it too, for the same reason;
  the owner withdraws signed in. An event after the claim (a status change, a
  refund, the order completing) treats it as the account's: an in-app
  notification, loyalty points for an order that completes later, its
  review invitations.
- **Orders placed as a guest later stay guest orders.** A signed-out checkout
  with an address an account has already verified is not attached: its
  success page and emails open it by uuid, which an account's order does not
  allow. The data export and the erasure still reach it through the verified
  address (`_subject_orders`).
- **One INFO line** per claim: the user id and the count, never the address.
