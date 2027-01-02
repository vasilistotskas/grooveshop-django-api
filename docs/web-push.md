# Web push for customers

Notices about orders, payments, parcels and restocks reach a customer's browser. Read this before you change
who receives a notice, what a lock screen shows, or how a device is kept.

| File | What it does |
|---|---|
| `src/notification/devices.py` | Registering a device, the allowed push services |
| `src/notification/web_push.py` | Sending one notice to one device |
| `src/notification/views/push.py` | The device endpoints |
| `src/notification/tasks.py` | `send_web_push`, the daily purge |
| `src/notification/enum.py` | `WEB_PUSH_TYPES` |

## Set up a store

A store needs customer accounts and `WEB_PUSH_ENABLED` (off by default).

- `tenant/resolve` gives the storefront `features.webPush` and `vapidPublicKey`. The key is empty while the
  feature is off, and an empty key means push is not offered.
- The switch also controls which recipients the generated privacy policy lists.
- Switching it off stops delivery, including jobs already in the queue.

### The VAPID key pair

Each store has its own pair, made by `tenant.validators.generate_vapid_keys`. The public key is the
uncompressed P-256 point in base64url. The private key is a PKCS8 PEM protected by the
[store encryption keys](secret-encryption.md).

- **Restore the pair with the database.** A new pair costs the store every subscription, because each browser
  subscribed with the old public key.
- Rotating the field encryption keeps the pair.
- A store without a pair, or with half of one, gets one at its next `Tenant.save`, whichever fields it writes.
- A save never changes an existing pair: an instance that holds another takes the row's, and a save that
  names the two fields is refused.
- `Tenant.replace_vapid_pair` replaces a pair. It takes both keys and, in one transaction, writes them and
  deletes the store's devices, which the push services would refuse from then on. Only staging uses it
  (`devtools.anonymise.credentials.arm_credentials`).
- A `QuerySet.update` does none of this.
- A staging refresh clears the pair ([staging refresh](staging-anonymise.md)), so the key stays empty until the
  store's next save.

## The device endpoints

All paths are under `/api/v1/notification/push/`. They share a budget of 30 requests a minute per signed-in
customer. A successful write answers `204`. With the feature off they answer `404`, except `unsubscribe`, which
still needs the customer to be signed in.

| Request | Body | Effect |
|---|---|---|
| `POST subscribe` | `endpoint`, `keys` (`p256dh`, `auth`), `language` (`el` or `en`) | Registers this browser or refreshes it |
| `POST devices` | optional `endpoint` | Lists the devices: `id`, `family`, `language`, `created`, `lastDelivered`, `current` |
| `POST unsubscribe` | `endpoint` | Removes the subscription before sign-out. Repeats succeed |
| `DELETE devices/{id}` | none | Removes one device. A missing one, or another account's, is `404` |

- `current` is true for the requested endpoint when the login that asks is the one that switched it on.
- Endpoints travel in request bodies, so they stay out of access logs.
- The two browser keys are unpadded base64url. Registration checks the 65-byte uncompressed P-256 point and
  the 16-byte authentication secret.
- The store indexes a SHA-256 digest, because an endpoint can be longer than a PostgreSQL B-tree entry.
- The full user agent is discarded.

## Registration

One endpoint has one row in a store.

- When another account registers it, the row gets a new id, so a queued job cannot follow the device to its
  new owner. The same account under a new login keeps the row and moves it to that login.
- An advisory lock on the endpoint makes accounts that register at once take it over one at a time.
- Registration locks the account first, as every path that ends a login does
  ([order of the locks](customer-sign-in.md#a-token-works-only-while-its-login-exists)). Then it reads the
  account again and checks that the login still signs the customer in. A login that ended meanwhile is `401`.
- An account keeps `PUSH_DEVICES_PER_ACCOUNT` (10) devices. One more replaces the one delivered to longest
  ago; a device never sent to counts from its last subscription.
- A device another transaction holds at that moment is left until the next registration, so two accounts
  taking over each other's devices never wait on each other.

## A device belongs to the login that added it

Its row keeps the key of the session that switched notices on (for a request with an API token, the session
the token was given to). The key is never shown.

**A notice goes to the device only while that session signs the customer in**, by the rule that lets a request
in (`core.api.tokens.session_data_signs_in`): the session row exists, is not expired, and names the account,
an active one, with its current password. Every send asks, so an ending that nothing announces (an expired
session, a password saved by a command) counts too.

Where an ending is known, the rows go at once:

| Ending | Devices removed |
|---|---|
| Sign-out, or a session ended from the account's session list | That login's (`user.services.logins.forget_session_devices`) |
| A changed email address, or a proof of the mailbox | Those of every other login (`end_other_logins`) |
| A password set, changed or reset | All (`end_app_access`) |
| Account deletion | All (`end_other_logins`, keeping none) |
| Deactivation | All |

A sign-out waits for a registration of its own session that has not committed yet, and removes that device
too. The customer's other devices stay.

An API token that ran out, or that the per-user limit took, is replaced on the session's next answer
(`SessionTokenStrategy.token_it_lacks`). The device names the session, not the token, so notices go on.

**So a customer who does not come back stops getting notices, order notices included.** A session lasts two
weeks (`SESSION_COOKIE_AGE`) from when it was last saved, and renewing its API token moves its end, up to the
token's thirtieth day (`core.api.tokens`). After a sign-out the customer switches notices on again on that
device.

## Sending a notice

`notification.services.create_user_notification` checks `WEB_PUSH_TYPES`. Order, payment, shipment, parcel and
favourite restock notices qualify. Price drops, loyalty, comments and untyped notices do not.

For a customer with devices and the feature on, one task per device is queued
[after commit](deferred-dispatch.md), with the recipient's UUID and the device id. A store without a key pair
queues none and logs one `ERROR` for the notice.

The task:

1. Checks the store, feature, account, event, device and the device's login again.
2. Sends to the push service. It reads the status and headers and never the body.
3. Holds no transaction or lock while the service answers, because the database ends a session that stays
   idle in one before the service's timeouts run out.

So a notice already on its way when its login ends can still arrive. The storefront also ends the
subscription in the browser. The answer is written by device id, so it never touches a device that has moved
to another account. The task's time limits are two and three times the sum of the two request timeouts,
because those bound each wait for bytes, not the whole answer.

### The payload

The worker and Safari receive the same UTF-8 JSON, encrypted with aes128gcm. The longest title and link stay
well inside the 4096 bytes every push service takes.

```json
{"web_push":8030,"notification":{"title":"Order #42 placed","body":"","lang":"en","tag":"786","navigate":"https://store.example/en/account/orders/42"}}
```

- The title is in the device's language. **Keep names, addresses and amounts off the lock screen.** An order
  number is fine. Never copy the in-app message into the body.
- The carrier events have their own titles, because the app supplies Greek only and the locker message holds
  an address. Review both translations before you admit a new event.
- The `tag` is the notification id, so a repeated delivery replaces its predecessor.
- The link opens the store's primary HTTPS domain in the storefront locale. A store with no primary domain
  sends nothing and logs an `ERROR`.

### Where a push may go

Registration and delivery both check `PUSH_SERVICE_HOSTS` (comma-separated). The defaults are the exact hosts
`fcm.googleapis.com`, `jmt17.google.com` (Chrome Beta, Dev and Canary, and Chromium) and
`updates.push.services.mozilla.com`, and subdomains of `.push.apple.com` and `.notify.windows.com`.

- A host is an ASCII DNS name with no label over 63 characters.
- A list that cannot be read, or is empty, stops the application at boot.
- Only HTTPS, with no user information or explicit port. Redirects are never followed.
- The request is a POST to one of these hosts only, so it does not go through [`safe_fetch`](safe-fetch.md),
  which downloads from any public address.
- A log names the list entry that admitted the host, since the name below a leading dot is the customer's
  choice.

### Timeouts, lifetime and failures

- Connect and read timeouts: `PUSH_CONNECT_TIMEOUT_SECONDS` (3) and `PUSH_READ_TIMEOUT_SECONDS` (10).
  Urgency: `PUSH_URGENCY` (normal). The VAPID token lasts 12 hours.
- A notice lives `PUSH_TTL_SECONDS` (86400, at least 1) from its creation. Every try, the first included,
  drops a notice past it, and the `TTL` header is what is left.

| Result | Action |
|---|---|
| 2xx | Recorded as the last delivery. It does not say the customer read it |
| 404 or 410 | The subscription is deleted |
| 429 or 5xx | Retried up to three times, never sooner than 10 s. `Retry-After` is honoured, in seconds or as a date. Without a readable one: 60 s after a 429 and 10 s after a 5xx, doubled each try. Dropped if the wait ends past its life |
| Connection failure or timeout | Retried after 10, 20 and 40 s, without the URL in the exception |
| Database, cache or broker unreachable | Retried the same way |
| The soft time limit passes | The notice is lost: the task fails with `SoftTimeLimitExceeded`, not retried |
| Any other response, redirects and 413 included | One `ERROR` with the store, service entry and status. Stops |

## The customer's data

- The admin shows device metadata read-only. No page adds, changes or deletes a device, and deleting a
  customer deletes their devices.
- The account export has device metadata and the latest registration time. The endpoint, digest, session key
  and keys stay out of both.
- Account deletion, erasure, store destruction and staging anonymisation remove subscriptions. The merchant
  offboarding dump omits them.
- The daily sweep, suspended stores included, removes a device whose session is gone or expired, and one with
  neither a delivery nor a new registration for `PUSH_SUBSCRIPTION_RETENTION_DAYS` (180).
