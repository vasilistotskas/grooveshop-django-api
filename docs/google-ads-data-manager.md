# Google Ads purchases from the server (Data Manager API)

Django reports a paid order to Google Ads from the server, beside the storefront's Google Ads tag, so a
purchase is not lost to an ad blocker or a closed tab. Read this before you change what is sent, how a
failure is retried, or how a store or the platform is connected.

| File | What it does |
|---|---|
| `src/google_ads_dm/signals.py`, `tasks.py` | When to send, and the send |
| `src/google_ads_dm/services.py` | Gates and the request body |
| `src/google_ads_dm/client.py` | The HTTP call, the credentials, what is retried |
| `src/order/checkout/google_ads_context.py` | The click id and consent the order stores |
| `src/core/order_event_log.py` | How an answer and a failure are recorded, shared with [GA4](ga4-measurement-protocol.md) |
| `src/order/admin/order_click_id_export.py` | The click id export |
| `src/tenant/credentials.py` | `tenant_google_ads_*` |

## Turn it on

### The platform, once

The platform's service account has **no key**: a key never expires, and a leaked one would write to every
Google Ads account that added the account. The celery worker reaches it through Workload Identity Federation
([Google's Kubernetes guide](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-kubernetes)):

1. Create a Google Cloud project of the platform's own, with the Data Manager, IAM, IAM Credentials,
   Security Token Service and Cloud Resource Manager APIs enabled. Add one service account without a key,
   and grant it the Service Usage Consumer role on the project
   ([set-up guide](https://developers.google.com/data-manager/api/get-started/set-up-access)).
2. Create a workload identity pool with an OIDC provider for the cluster: the issuer of the cluster's API
   server, the cluster's JWKS uploaded (the issuer is not public), `google.subject=assertion.sub`, and a
   condition that admits the production namespace alone.
3. Let only the celery worker's Kubernetes service account impersonate it
   (`roles/iam.workloadIdentityUser` for
   `principal://iam.googleapis.com/projects/<number>/locations/global/workloadIdentityPools/<pool>/subject/system:serviceaccount:<namespace>:<service
   account>`).
4. Create the credential configuration. It is an `external_account` file with no secret.

   ```bash
   gcloud iam workload-identity-pools create-cred-config <provider> \
     --service-account=<email> --credential-source-file=<token path> \
     --credential-source-type=text --output-file=<file>
   ```

5. Mount it. The celery worker mounts a projected service account token whose audience is `https:` followed by
   the provider's name, and the configuration. The backend mounts the configuration alone, to show the email.
   `GOOGLE_DATA_MANAGER_CREDENTIALS_FILE` is the configuration's path in both.

The manifests, the Google Cloud names and the way to check the exchange by hand are in
`grooveshop-infrastructure/docs/google-ads.md`.

google-auth checks nothing of the configuration, so `google_ads_dm.client` checks it against an allow-list and
refuses anything else as "not an external_account credential configuration":

- exactly the seven keys `create-cred-config` writes (`universe_domain`, `type`, `audience`,
  `subject_token_type`, `token_url`, `credential_source`, `service_account_impersonation_url`);
- Google's fixed values (`googleapis.com`, `external_account`, the JWT token type,
  `https://sts.googleapis.com/v1/token`);
- a provider's full name as `audience`, an absolute path to a plain-text token file, and the
  `generateAccessToken` URL of a `...@<project>.iam.gserviceaccount.com` account.

### Each store

1. In Google Ads (Admin, Access and security), the store adds the service account's email as a user with
   Standard access ([account
   access](https://developers.google.com/google-ads/api/docs/oauth/service-accounts#account_access_setup);
   a service account cannot have Email only access). The store finds the email on the tenant's Marketing
   tab (`display_google_ads_service_account`); there is none while the platform has no usable configuration.
   **Without this step Google answers 403 for every order.**
2. The store sends the platform team its customer ID (10 digits, no dashes), the manager's customer ID when
   the account is reached through one, and the ID of its purchase action (Goals, Conversions, the one with
   source Website, which the tag feeds).
3. **Platform staff** check that the account belongs to the store, then set the three ids on the Marketing
   tab, beside the Google Ads conversion ID and labels. A store role cannot set them, because they choose
   which Google Ads account receives the store's purchases through the one service account
   (`tenant.role_scopes`). The store sees them read-only.
4. Switch on `GOOGLE_ADS_SERVER_PURCHASES_ENABLED` in the store's settings.

The browser tag works independently. A new data source has a 14-day trial: its conversions show in reporting
but do not feed bidding, and it cannot update the tag's values. After the trial they are biddable.

## When a purchase is sent

One purchase per order, at the moment the storefront's tag reports the conversion:

| The order was placed to be paid | Sent on |
|---|---|
| Online | `order_paid`: the provider's webhook, or staff |
| Offline (cash on delivery, bank transfer, in store) | `order_created`, as the success page reports it then; the courier's remittance can come days later |

- An order placed offline is ignored on `order_paid` (`Order.placed_offline`, shared with `ga4_mp` and
  `meta_capi`), so switching reporting on between placement and remittance cannot send it with the
  remittance time.
- "Placed" is the settlement of the order's pay way when the order was inserted (`Order.placed_settlement`,
  never edited). An unpaid online order that staff switch to bank transfer is still sent when its payment is
  confirmed, and an offline order moved to an online pay way is not sent twice.

The moment is `OrderQuerySet.with_purchase_time`, which the click id export reads too:

- placed offline: when it was placed;
- placed online: when it was paid (the first payment update to `COMPLETED` in its history, or the courier's
  collection on the ledger), or when placed if discounts and gift cards covered it in full.

It is read when the signal is sent and travels with the task, so a retry or a redelivered copy reports the
same `eventTimestamp`. An order whose history holds no payment is not sent, and an `ERROR` names it.

## What is sent

| Field | Value |
|---|---|
| `destinations` | The store's customer ID (and manager ID when set) and its purchase conversion action ID |
| `consent` | `ad_user_data` and `ad_personalization` of the order's context, `CONSENT_GRANTED` or `CONSENT_DENIED` |
| `encoding` | `HEX` |
| `eventTimestamp` | The moment above |
| `transactionId` | The order's id, which the tag reports on the success page (`useCheckoutSuccess`), so Google deduplicates |
| `conversionValue`, `currency` | `amount_due` and the order's currency, the figures the tag reports |
| `eventSource` | `WEB` |
| `adIdentifiers` | The first of `gclid`, `gbraid`, `wbraid` the context holds |
| `userData` | Hashed email and phone, **only when `ad_user_data` was granted** |

The storefront sends the click id and consent at order creation, as `POST /order`'s `google_ads` object, only
for a shopper who accepted advertising cookies. They are stored on `order.metadata['google_ads']`, validated
and never repaired. They are personal data (`Order.PERSONAL_METADATA`): exported and erased with the buyer,
and scrubbed by the staging anonymiser with the rest of the metadata.

## When nothing is sent

| Case | What is recorded |
|---|---|
| `GOOGLE_ADS_SERVER_PURCHASES_ENABLED` is off, the platform has no credentials file, the store has no customer ID or conversion action ID, or it is suspended | Only an INFO log line, or a store that never opted in would get a row per paid order |
| No `google_ads` context (the shopper did not accept advertising cookies) | A `SKIPPED` row, reason `no_context` |
| No click id, and no email or phone that may be sent (`ad_user_data` denied) | A `SKIPPED` row, reason `no_identifier`, because Google refuses an event with no identifier |

There is no age limit: Google states none, and only recommends uploading within 24 hours of the tag's event.

## Retry and the log

`GoogleAdsDmEventLog` holds one row per order, claimed under an advisory lock on the order. The rules are
`core.order_event_log`'s: a row that is not `PENDING` ends the task.

### What is retried

| Failure | Retried |
|---|---|
| No HTTP answer (connection error or timeout), from a token call or the API | Yes |
| A token call (exchange or impersonation) answers 408, 429 or any 5xx | Yes (`_TokenRequest`: google-auth's own list leaves out 502) |
| HTTP 408, 500, 502, 503, 504, or `error.status` `UNAVAILABLE`, `INTERNAL`, `DEADLINE_EXCEEDED`, `UNKNOWN` or `ABORTED` | Yes, as Google's [error guide](https://developers.google.com/data-manager/api/devguides/concepts/understand-errors) says |
| 429 `RESOURCE_EXHAUSTED` | Yes, unless `metadata.quota_limit` is `IngestionMutateRequestsPerDayPerProject`: the daily quota resets at midnight Pacific, so a retry in minutes fails |
| A transient database error before the send | Yes. A save that fails after a send sends again, and Google drops it by `transactionId` |
| Any other HTTP answer (400, 403, 404, a 401 that two refreshes did not mend, the daily quota...) | No |
| A configuration that cannot be read or is not the platform's kind, a token call refused with another 4xx, a pod with no projected token or an unreadable one, an unusable token answer | No |

The last row's two "unreadable" cases name only the error's type or "no token in the answer"
(`_PlatformCredentials`). They leave no token behind, so the next send refreshes again. A retry would meet
the same mount or permissions, because kubelet swaps a projected token in atomically.

A retried send keeps the row `PENDING`: backoff 10 s to 600 s with jitter, 5 retries. The last attempt marks
it `FAILED`, with Google's `http_status`, message and fields when Google answered.

### When a task runs out of retries

`OrderEventSenderTask.on_failure` queues `mark_order_event_log_failed`, which moves a still-`PENDING` row to
`FAILED` and retries database errors for about an hour. There is no time-window sweep, so a delayed retry is
never cut short. Only an attempt that held the send lock fails the row, because another copy holding the lock may still be
retrying. So when a wait for the lock runs out (`LockWaitRanOut`) or the database fails before the lock on the
very last attempt, the row stays `PENDING` (the module docstring of `src/core/order_event_log.py` lists the
other cases).

### What the row keeps

| Status | Meaning |
|---|---|
| `SENT` | Google accepted the request. `request_id` is the response's `requestId`, to look its status up with |
| `FAILED` | `error_message` is `Google Ads answered HTTP <status>: ` and Google's `error.message` and each `fieldViolations` path and description (never a value), cut at 2,000 characters. After a retryable answer on the last attempt it starts `The Data Manager API answered HTTP <status>, to retry: ` |

Each `fieldWarnings` entry is logged at WARNING with its field and description. A 2xx is only Google's
synchronous validation: processing goes on after the answer.

- The `payload` is the body without the click id and the hashed email and phone.
- The projected, federated and access tokens are never stored, logged or put in an error message.
  google-auth writes each token call with headers and body at DEBUG, so `LOGGING` holds the `google` and
  `urllib3` loggers at WARNING in every environment (`src/settings/logging.py`).
- Rows are purged after `GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS` (90) by
  `purge-expired-google-ads-dm-event-logs`. It cannot be shorter than `DEFERRED_DISPATCH_RETENTION_DAYS`
  (system check `google_ads_dm.E001`), or a replayed copy would send the purchase again.
- Each store keeps its own log: that store's admin, System, Audit & Logs, Google Ads Event Log (superusers
  only).

One `AuthorizedSession` per process refreshes the token when it is not valid, and on a 401 refreshes and
sends again (at most twice). The first refresh is two calls: the exchange of the projected token at Google's
Security Token Service, then `generateAccessToken`. A later one calls `generateAccessToken` alone while the
federated token is still valid.

### Settings

`src/settings/integrations.py`: `GOOGLE_DATA_MANAGER_CREDENTIALS_FILE` (the configuration's path, empty = off
for every store), `GOOGLE_DATA_MANAGER_INGEST_ENDPOINT`, `GOOGLE_ADS_DM_TIMEOUT_SECONDS` (the request's
timeout, which each token call gets too), `GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS`.

## What store staff see

A store can upload offline conversions itself, so the click id is on the order admin, for anyone who may
view orders.

- The order page's "Additional Information" tab shows the click id, its type (`gclid`, `gbraid` or `wbraid`,
  the first the order holds, as is sent) and when the order saved it (`saved_at`, stamped by the server). An
  order with no click id shows none of the three.
- The list action "Export ad click IDs (CSV)" writes one row per selected order that has a click id and
  counts as a purchase: order number, purchase time, amount due, currency, status and those three columns.
  Times are in the store's time zone in a format Google Ads reads from a file. A message says how many orders
  were left out and why. A selection over `MAX_EXPORT_ROWS` is refused. Nothing about the buyer is in it.
- Only Google's click ids are there. Meta's `fbc` is not, because Meta puts `fbclid` on organic links too
  (`order.checkout.attribution`).

A customer's data export and erasure cover the click id and `saved_at` ([gdpr-erasure.md](gdpr-erasure.md)),
and the privacy policy names the click id among what an order keeps of the visit
(`PRIVACY_ORDER_ATTRIBUTION`, `src/page_config/legal_texts.py`).

## Check a request by hand

Run this in a celery worker's shell. The worker alone has the projected token and may impersonate the service
account; in the backend the token request fails ("the pod has no projected token to exchange").

`google_ads_dm.client.send(body, validate_only=True)` adds `validateOnly` to the body. Google validates the
request without executing it (the answer is an `IngestAnswer`, with Google's `error` when it refuses), and
request status and diagnostics exist only for a request sent without it.
Google does not say whether a validate-only answer carries `fieldWarnings`, so do not rely on it. Build the
body with `google_ads_dm.services.build_purchase_body` for a paid order whose context you hold; a row's
`payload` lacks the identifiers.

## The API

From Google's [send events](https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events),
[formatting](https://developers.google.com/data-manager/api/devguides/concepts/formatting), limits and
`events:ingest` reference pages:

- `POST https://datamanager.googleapis.com/v1/events:ingest`, OAuth scope
  `https://www.googleapis.com/auth/datamanager`, authorised by a Google Cloud **service account** that the
  store adds as a user of its Google Ads account. No developer token. The Google Ads API's offline-click
  upload takes no new adopters, which is why this uses the Data Manager API.
- A request has `destinations` (`operatingAccount` with `accountType` `GOOGLE_ADS` and the customer ID;
  `loginAccount` for a manager account; `productDestinationId`, the conversion action ID), `consent`
  (`adUserData`, `adPersonalization`), `encoding` (`HEX` or `BASE64`), `validateOnly` and `events` (up to
  2,000).
- An event has `eventTimestamp` (RFC 3339), `transactionId`, `conversionValue`, `currency`, `eventSource`
  (`WEB` or `APP` when set), `adIdentifiers` and `userData.userIdentifiers` (`emailAddress`, `phoneNumber`,
  hashed).
- **An event needs an identifier**: an ad identifier, user data or an IP address. If any event fails
  validation the whole request fails.
- **The conversion action must be a `WEBPAGE` one** (Website), the action the browser tag feeds.
- **Deduplication** is by `transactionId` within the action. On a match the uploaded value and currency
  replace the tag's, user data is added only if the tag had none, and other fields do not overwrite.
- **Before hashing**, an email is trimmed and lowercased, and on `gmail.com` and `googlemail.com` loses the
  dots and `+tag` of its local part; a phone is E.164 with its `+`. Both are SHA-256, hex
  (`google_ads_dm.services.normalise_email`).
- Quota: 300 requests a minute and 100,000 a day per Google Cloud project.
