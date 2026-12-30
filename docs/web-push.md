# Web push for customers

## Store setup

A store needs customer accounts and `WEB_PUSH_ENABLED` (off by default).
The store configuration from `tenant/resolve` gives the storefront
`features.webPush` and `vapidPublicKey`. The latter is empty while the
feature is off, and after a staging refresh, which clears the pair
([staging refresh](staging-anonymise.md)): an empty key means push is not
offered. The switch also controls which recipients the generated
privacy policy lists. Switching it off stops delivery, including jobs
already waiting in the queue.

Each store has a separate VAPID pair. Creation and migration use
`tenant.validators.generate_vapid_keys`. The public key is the uncompressed
P-256 point encoded as base64url. The private key is a PKCS8 PEM protected
by the [store encryption keys](secret-encryption.md). Restore the pair
with the database. A new VAPID pair costs the store every subscription
because each browser subscribed with the old public key. Rotating field
encryption preserves the underlying VAPID pair.

## Device requests

All routes below are relative to `/api/v1/notification/push/`. They share
a budget of 30 requests per minute per signed-in customer. A successful
write returns 204. A closed feature returns 404 except for unsubscribe,
which still requires the customer's sign-in.

| Request | JSON body | Effect |
|---|---|---|
| POST `subscribe` | `endpoint`, `keys` containing `p256dh` and `auth`, and `language` (`el` or `en`) | Register this browser or refresh its subscription. |
| POST `devices` | An optional `endpoint` | Return the customer's devices with `id`, `family`, `language`, `created`, `lastDelivered` and `current`. Only the requested endpoint matches. |
| POST `unsubscribe` | `endpoint` | Remove the customer's subscription before signing out. Repeated calls succeed. |
| DELETE `devices/{id}` | None | Remove one of the customer's devices. A missing device or another account's id returns 404. |

Keep endpoints in request bodies so they stay out of access logs.
The two browser keys are unpadded base64url. Registration checks the
65-byte uncompressed P-256 point and the 16-byte authentication secret.
The store indexes a SHA-256 digest because an endpoint can exceed the
PostgreSQL B-tree entry limit. The full user agent is discarded.

One endpoint belongs to one account in that store. Moving it gives it a
new id so a queued job cannot follow the device to a new owner. An advisory
lock on the endpoint makes accounts that register it at once take it over one
at a time.

Registration locks the account and, under that lock, checks that it is active
and that the request's API token or session still signs it in: a request whose
login ended while it ran answers 401. Ending an account's logins takes the same
lock, so a device is either removed with them or refused. The lock also serves
`PUSH_DEVICES_PER_ACCOUNT` (10). One more device takes the place of the one
delivered to longest ago; a device nothing was sent to yet counts from when it
last subscribed. A device that another transaction holds at that moment is left
until the next registration, so two accounts that take over each other's
devices never wait on one another.

A push needs no sign-in, so what ends an account's logins removes its devices
too (`user.services.logins.end_app_access`): a password change or reset, an
email change, a mailbox proof, and the account's own deletion. Deactivating
an account removes them as well, and they do not come back with it. The
storefront registers the browser again after the next sign-in. Ending one
session from the account's session list removes no device: a device is not
tied to a session, and the customer removes it from the device list.

## Delivery and lock-screen text

`notification.services.create_user_notification` checks `WEB_PUSH_TYPES`
in `src/notification/enum.py`. Order, payment, shipment, parcel and
favourite restock notices qualify. Price drops, loyalty, comments and
untyped notices do not. One query finds the device ids. For a customer
with devices and the feature on, [dispatch after commit](deferred-dispatch.md)
queues one task per device with the recipient UUID and device id.

The task checks the store, feature, account, event and device again. Its
time limits are two and three times the sum of the two request timeouts,
because those bound each wait for bytes and not the whole answer. It reads
the status and headers of an answer and never its body. It
holds no transaction or lock while the push service answers, because the
database ends a session that stays idle in one before the service's
timeouts run out. So a notice already on its way when its device is signed
out can still arrive: the storefront also ends the subscription in the
browser. What the answer writes names the device by id, so it never touches
a device that has moved to another account meanwhile.

The worker and Safari receive the same UTF-8 JSON, encrypted with aes128gcm.
The longest title and link stay well inside the 4096 bytes every push service
takes. An example before encryption follows.

```json
{"web_push":8030,"notification":{"title":"Order #42 placed","body":"","lang":"en","tag":"786","navigate":"https://store.example/en/account/orders/42"}}
```

The title is in the device language. Keep names, addresses and amounts
off the lock screen. An order number is fine. Never copy the in-app
message into the body. The carrier events have separate catalogue titles
because the app supplies Greek alone and the locker message includes an
address. Review both translations before admitting a new event. The tag
is the notification id so a repeated delivery replaces its predecessor.
The link opens the store's primary HTTPS domain in the storefront locale. A
store with no primary domain sends nothing and logs an ERROR.

Registration and delivery both check `PUSH_SERVICE_HOSTS`, a comma-separated
list. The defaults are the exact hosts `fcm.googleapis.com`,
`jmt17.google.com` (Chrome Beta, Dev and Canary, and Chromium) and
`updates.push.services.mozilla.com` and subdomains of `.push.apple.com`
and `.notify.windows.com`. A host is a DNS name in ASCII with no label over
63 characters. A log names the list entry that admitted it, since the name
below a leading dot is the customer's choice. A list that cannot be read, an empty one
included, stops the application at boot. HTTPS alone is accepted, without
user information or an explicit port. Redirects are never followed. The
request is a POST to one of these hosts only, so it does not go through
[`safe_fetch`](safe-fetch.md), which downloads from any public address. The connect and read
timeouts are `PUSH_CONNECT_TIMEOUT_SECONDS` (3) and `PUSH_READ_TIMEOUT_SECONDS`
(10). The request uses `PUSH_URGENCY` (normal). Its VAPID token is good for
12 hours.

A notice lives `PUSH_TTL_SECONDS` (86400, at least 1) from its creation. Every
try, the first one included, drops a notice that is past it, and the `TTL`
header of a request is what is left of that life.

| Service result | Action |
|---|---|
| 2xx | Record acceptance as the last delivery. This says nothing about whether the customer read it. |
| 404 or 410 | Delete the subscription. |
| 429 or 5xx | Retry up to three times, never sooner than 10 seconds. Honour Retry-After in seconds or as an HTTP date. Without one, or with one that cannot be read, wait 60 seconds after a 429 and 10 after a 5xx, doubled with each try. Drop the notice when the wait ends past its life. |
| Connection failure or timeout | Retry after 10, 20 and 40 seconds, without carrying the URL in the exception. |
| Database, cache or broker unreachable | Retry the same way. |
| The task passes its soft time limit | The notice is lost: the task fails with `SoftTimeLimitExceeded`, which is not retried. |
| Other responses, including redirects and 413 | Log the store, service list entry and status once at ERROR. Stop. |

## The customer's data

The admin shows device metadata read-only: no page of its own adds, changes
or deletes a device, and deleting a customer deletes theirs. The account export includes
device metadata and the most recent registration time. The endpoint,
digest and keys stay out of both. Account deletion, erasure, store
destruction and staging anonymisation remove subscriptions. The merchant
offboarding dump omits them. The daily retention sweep includes suspended
stores and removes a device after `PUSH_SUBSCRIPTION_RETENTION_DAYS`
(180) without either a delivery or a new registration.
