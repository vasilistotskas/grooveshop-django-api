# Google Ads purchases from the server (Data Manager API)

Reports a paid order to Google Ads from the server, beside the storefront's
own Google Ads tag, so a purchase is not lost to an ad blocker or a closed
tab. Source: `src/google_ads_dm/` (`models.py`, `signals.py`, `tasks.py`,
`services.py`, `client.py`), `src/order/checkout/google_ads_context.py` (the
click id and consent the order stores), `src/core/order_event_log.py` (how an
answer and a final failure are recorded, shared with `ga4_mp`:
`docs/ga4-measurement-protocol.md`), `src/order/models/order.py`
(`Order.placed_settlement`, `Order.placed_offline`), `src/tenant/credentials.py`
(`tenant_google_ads_*`), `src/tenant/tasks.py` and `src/settings/schedule.py`.
The code wins over this page.

## What store staff see

The store can upload its own offline conversions, so the click id is on the
order admin (`src/order/admin/`), for anyone who may view orders, as the order
source is:

- The order page's "Additional Information" tab shows the click id, its type
  (`gclid`, `gbraid` or `wbraid`: the first the order holds, as is sent) and
  when the order saved it (`saved_at`, stamped by the server: the browser's
  own capture time is not sent, so an order saved without it shows none). An
  order with no click id has none of the three fields.
- The order list's "Export ad click IDs (CSV)" action
  (`src/order/admin/order_click_id_export.py`) writes one row per selected order
  that holds a click id and counts as a purchase: the order number, the
  purchase time, the amount due, the currency, the status, and the three
  columns above. Which orders, the number, the time, the amount and the
  currency are the ones "What is sent, and when" describes; the times are in
  the store's time zone in a format Google Ads reads from a file. A message says
  how many selected orders were left out and why, and a selection over
  `admin.export.MAX_EXPORT_ROWS` is refused. Nothing about the buyer is in it,
  and it is not an export of orders.
- Only Google's click ids are there. Meta's `fbc` is not: Meta puts `fbclid` on
  organic links too (`order.checkout.attribution`), so it names no ad click.

A customer's data export and erasure cover the click id and `saved_at` with
the rest of `metadata['google_ads']` (`Order.PERSONAL_METADATA`,
`docs/gdpr-erasure.md`). The privacy policy names it among what an order keeps of
the visit (`PRIVACY_ORDER_ATTRIBUTION`, `src/page_config/legal_texts.py`).

## The API, as Google's documentation states it

(<https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events>,
`.../api/devguides/concepts/formatting`, `.../api/limits`,
`.../api/reference/rest/v1/events/ingest`)

- `POST https://datamanager.googleapis.com/v1/events:ingest`, OAuth scope
  `https://www.googleapis.com/auth/datamanager`. The call is authorised by a
  Google Cloud **service account**, which the store adds as a user of its own
  Google Ads account. There is no developer token, and the service account
  has no key: the platform reaches it through Workload Identity Federation
  ("Turning it on" below). The Google Ads API's
  offline-click upload no longer takes new adopters (15 June 2026), which is
  why this uses the Data Manager API.
- Request: `destinations` (`operatingAccount` with `accountType` `GOOGLE_ADS`
  and the 10-digit customer ID without dashes; `loginAccount` when a manager
  account is the one the credentials are a user of; `productDestinationId`,
  the conversion action ID), `consent` (`adUserData`, `adPersonalization`:
  `CONSENT_GRANTED` or `CONSENT_DENIED`), `encoding` (`HEX` or `BASE64`, for
  hashed identifiers), `validateOnly`, and `events` (up to 2,000 per request).
- An event: `eventTimestamp` (RFC 3339), `transactionId`, `conversionValue`,
  `currency`, `eventSource` (`WEB` or `APP` when set), `adIdentifiers`
  (`gclid`, `gbraid` or `wbraid`), `userData.userIdentifiers`
  (`emailAddress`, `phoneNumber`, hashed).
- **At least one identifier is required**: an ad identifier, user data, or an
  IP address. If any event fails validation, the whole request fails and
  none is processed. That is the verdict of the synchronous validation only:
  Google processes each destination after it answers, and "request status and
  diagnostics" of a request that succeeded without `validateOnly` are read
  later with the `requestId` the response carries. Optional fields that
  failed validation come back as `fieldWarnings` (`field`, `description`,
  `reason`) on an otherwise successful response.
- **The conversion action must be a `WEBPAGE` one** (Website, in the Google
  Ads UI): the action the browser tag already feeds.
- **Deduplication**: Google matches `transactionId` against the tag's within
  the action. On a match the uploaded `conversionValue` and `currency`
  replace the tag's, user data is added only if the tag had none, and other
  fields (the click id) do not overwrite the tag's. Without a match the event
  is a new conversion.
- **Formatting before hashing**: an email is trimmed, lowercased, and for
  `gmail.com` and `googlemail.com` loses the dots and the `+tag` in its local
  part; a phone number is E.164 with its `+`. Both are SHA-256 hashed and
  hex-encoded (`google_ads_dm.services.normalise_email`).
- Quota: 300 requests a minute and 100,000 a day per Google Cloud project.
  One request per paid order is far below that.
- **A new data source has a 14-day trial**: its conversions show in reporting
  but are not used for bidding, and value updates to the tag's conversions
  are off. After the trial they become biddable.

## What is sent, and when

One purchase per order, at the moment the storefront's tag reports the
conversion (`google_ads_dm.signals`): on `order.signals.order_paid` for an
order placed to be paid online (the provider's webhook, seconds after
checkout, or staff), and on `order.signals.order_created` for an order placed
to be paid offline (cash on delivery, bank transfer, in-store), which the
success page reports when it is placed while the courier's remittance can come
days later. `_on_order_paid` ignores an order placed offline altogether via
`Order.placed_offline` (shared with `_on_order_created`, `ga4_mp.signals` and
`meta_capi.signals`), so switching reporting on between placement and
remittance cannot send the order with the remittance time. "Placed" is the
settlement the order's pay way had when the order was inserted
(`Order.placed_settlement`, never edited), so an unpaid online order that staff
switch to bank transfer is still sent when its payment is confirmed, and an
order placed offline is not sent again if it is later moved to an online pay
way. The column's rollout and backfill are in
`docs/ga4-measurement-protocol.md`.

The moment is `OrderQuerySet.with_purchase_time` (`src/order/managers/order.py`),
which the click ID export reads too: when an order placed offline was placed,
and when one placed online was paid (the first payment update to `COMPLETED` in
its history, the courier's collection on the ledger, or its placement when
discounts and gift cards covered it in full). It is read when the signal is
sent and travels with the task, so a retry or a redelivered copy reports the
same `eventTimestamp`. An order whose history holds no payment is not sent, and
an ERROR log names it.

| Field | Value |
|---|---|
| `destinations` | the store's `google_ads_customer_id` (and `google_ads_login_customer_id` when set) and its `google_ads_purchase_conversion_action_id`. |
| `consent` | `ad_user_data` and `ad_personalization` of the order's `google_ads` context, as `CONSENT_GRANTED` / `CONSENT_DENIED`. |
| `encoding` | `HEX`. |
| `eventTimestamp` | the moment above. |
| `transactionId` | the order's id: what the storefront's tag reports on the success page (`useCheckoutSuccess`), so Google deduplicates the two. |
| `conversionValue`, `currency` | `amount_due` and the order's currency: the figures the tag reports. |
| `eventSource` | `WEB`. |
| `adIdentifiers` | the first of `gclid`, `gbraid`, `wbraid` the context holds. |
| `userData` | the hashed email, and the hashed phone, **only when `ad_user_data` was granted**. |

The click id and the consent are sent by the storefront at order creation, as
`POST /order`'s `google_ads` object, and only for a shopper who accepted
advertising cookies. They are stored on `order.metadata['google_ads']`,
validated and never repaired, and are personal data
(`Order.PERSONAL_METADATA`, exported and erased with the buyer, scrubbed by
the staging anonymiser with the rest of the metadata).

## When nothing is sent

| Case | What is recorded |
|---|---|
| The store setting `GOOGLE_ADS_SERVER_PURCHASES_ENABLED` is off, the platform has no `GOOGLE_DATA_MANAGER_CREDENTIALS_FILE`, the store has no customer ID or no conversion action ID, or the store is suspended | Nothing but an INFO log line: a store that has not opted in would otherwise get a row per paid order. |
| The order has no `google_ads` context (the shopper did not accept advertising cookies) | A `GoogleAdsDmEventLog` row, `SKIPPED`, reason `no_context`. |
| No click id, and no email or phone the shopper allowed to be sent (`ad_user_data` denied) | A row, `SKIPPED`, reason `no_identifier`: Google refuses an event with no identifier. |

No age limit is applied: Google's page states none, and only recommends
uploading within 24 hours of the tag's event.

## Retry, idempotency, the log

`GoogleAdsDmEventLog` holds one row per order, claimed under an advisory lock
on the order like `ga4_mp` (`core.order_event_log` holds the rules): a row
whose status is not `PENDING` ends the task.

- **Retried when no HTTP answer came back** (a connection error or a
  timeout, from a token call or from the API), **when a token call (the
  exchange or the impersonation) answers 408, 429 or any 5xx** (a failure
  on Google's side, a gateway's 502 included, is not a refusal; neither of
  these two calls marks its errors retryable, and google-auth's own
  `DEFAULT_RETRYABLE_STATUS_CODES` leaves out 502, so
  `google_ads_dm.client._TokenRequest` decides) **and when Google answers with what its "Understand API errors" page says to retry**
  (`.../api/devguides/concepts/understand-errors`): HTTP 408, 500, 502, 503
  and 504, an `error.status` of `UNAVAILABLE`, `INTERNAL`,
  `DEADLINE_EXCEEDED`, `UNKNOWN` or `ABORTED`, and 429 (`RESOURCE_EXHAUSTED`)
  unless the `ErrorInfo` detail's `metadata.quota_limit` is
  `IngestionMutateRequestsPerDayPerProject`: the daily quota resets at
  midnight Pacific Time, a retry in minutes fails again. The mapping is
  `google_ads_dm.client`'s, not the shared recorder's. A transient database
  error before the send is retried too (`core.retry.TRANSIENT_DB_ERRORS`; a
  retry after a send whose save failed sends again, which Google drops by
  `transactionId`). The row stays
  `PENDING`, with `retry_backoff=10`, at most 600 s, jitter, `max_retries=5`.
  The last attempt marks the row `FAILED`; when Google answered it, the row
  keeps that `http_status` and Google's message and fields, as for a refusal.
  When the send runs out of retries (or fails on an error it does not retry),
  `OrderEventSenderTask.on_failure` (`src/core/order_event_log.py`) queues
  `core.order_event_log.mark_order_event_log_failed` in the store's schema to
  move a still-`PENDING` row to `FAILED`; that task retries database errors
  with backoff (10 retries, about an hour at most). There is no time-window
  sweep, so a delayed retry is never cut short. Only an attempt that held
  the order's send lock (`holding_send_lock`) fails the row: one that failed
  before taking it (its wait for another copy ran out, as `LockWaitRanOut`,
  or the database failed first) never does, even on its last attempt, since
  the holder may still be retrying. So when the database fails before the
  lock on the very last attempt, the row stays `PENDING`.
- **Any other HTTP answer ends the task.** 2xx is `SENT`; any other status
  (400, 403, 404, a 401 that two refreshes did not mend, the daily
  quota...) is `FAILED` with its `http_status`, logged at ERROR, never
  retried. A credential configuration that cannot be read or is not the
  platform's kind (see "Turning it on"), a token call Google refuses (any
  other 4xx, such as 400, 401 or 403), a pod without its projected token, a projected token that cannot be
  read, and a token answer that cannot be used (not JSON, not the shape
  google-auth reads, or without a non-empty text token) are `FAILED`
  without a retry. The last two name only the error's type, or "no token in
  the answer" (`google_ads_dm.client._PlatformCredentials`), and leave no
  token behind, so the next send refreshes again: kubelet
  swaps a projected token in atomically, so a token that cannot be read is
  the pod's mount or permissions, which a retry meets again.
- **Google's answer is kept on the row.** `SENT` is "Google accepted the
  request": the row's `request_id` is the `requestId` of the response, to
  look the request's status up with. `error_message` of a `FAILED` row is
  `Google Ads answered HTTP <status>: ` followed by Google's `error.message`
  and each `fieldViolations` entry's `field` path and `description` (never a
  value), cut at 2,000 characters (after a retryable answer on the last
  attempt it starts `The Data Manager API answered HTTP <status>, to retry: `
  instead). Each `fieldWarnings` entry is logged at
  WARNING (`google_ads_dm.tasks`) with its field and description.
- The projected token, the federated token and the access token are never
  stored or put in an error message, and never logged: google-auth writes
  each token call and each authorised request with its headers and body at
  DEBUG, so `LOGGING` holds the `google` logger (with `urllib3`) at WARNING
  in every environment, whatever the root's level (`src/settings/logging.py`).
  One `google.auth` `AuthorizedSession` per process: it
  refreshes the token when it is no longer valid, and on a 401 refreshes it
  and sends the request again (at most twice). The first refresh is two
  calls: the exchange of the projected token at Google's Security Token
  Service for a federated token, then `generateAccessToken` for the service
  account with it. A later refresh calls `generateAccessToken` alone while
  the federated token is still valid (a refresh after a 401, for one), and
  exchanges the projected token again first once it is stale or expired
  (google-auth's
  `impersonated_credentials.Credentials._perform_refresh_token`). The
  platform's timeout (`GOOGLE_ADS_DM_TIMEOUT_SECONDS`) is the request's
  `timeout`, which the session also gives each token call.
- The row's `payload` is the body without the click id and the hashed email
  and phone. Rows are purged after `GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS`
  (90) by the daily `purge-expired-google-ads-dm-event-logs` entry. The setting
  cannot be shorter than `DEFERRED_DISPATCH_RETENTION_DAYS` (a system check
  error, `google_ads_dm.E001`): a purged `SENT` row would let a replayed copy
  send the purchase again. Each store keeps its own log: open that store's
  admin, System, Audit & Logs, Google Ads Event Log (superusers only).

Settings (`src/settings/integrations.py`):
`GOOGLE_DATA_MANAGER_CREDENTIALS_FILE` (the path of the platform's credential
configuration, empty = off for every store), `GOOGLE_DATA_MANAGER_INGEST_ENDPOINT`,
`GOOGLE_ADS_DM_TIMEOUT_SECONDS`, `GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS`.

## Turning it on

### The platform, once (keyless)

The platform's service account has no key: a key never expires, and leaked
it would write to every Google Ads account that added the account. The
celery worker reaches it through Workload Identity Federation instead
(Google's [Kubernetes guide](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-kubernetes)):

1. A Google Cloud project of the platform's own, with the Data Manager, IAM,
   IAM Credentials, Security Token Service and Cloud Resource Manager APIs
   enabled, and one service account in it, without a key, granted the Service
   Usage Consumer role on the project so it may send requests for it
   (Google's [set-up guide](https://developers.google.com/data-manager/api/get-started/set-up-access)).
2. A workload identity pool with an OIDC provider for the cluster: the issuer
   of the cluster's API server, the cluster's JWKS uploaded (the issuer is
   not public), `google.subject=assertion.sub`, and a condition that admits
   the production namespace alone.
3. Only the celery worker's Kubernetes service account may impersonate the
   service account (`roles/iam.workloadIdentityUser` for
   `principal://iam.googleapis.com/projects/<number>/locations/global/workloadIdentityPools/<pool>/subject/system:serviceaccount:<namespace>:<service account>`).
4. The credential configuration (`gcloud iam workload-identity-pools
   create-cred-config <provider> --service-account=<email>
   --credential-source-file=<token path> --credential-source-type=text
   --output-file=<file>`; `--output-file` is required): an
   `external_account` file that holds no secret, only the provider, the token
   endpoint, the path of the projected token and the service account to
   impersonate. Django loads it with google-auth's identity-pool credentials
   (`google_ads_dm.client`) after checking it as an allow-list, since
   google-auth checks none of it: exactly the seven keys `create-cred-config`
   writes (`universe_domain`, `type`, `audience`, `subject_token_type`,
   `token_url`, `credential_source`, `service_account_impersonation_url`)
   and no other, Google's fixed values (`googleapis.com`, `external_account`,
   the JWT token type, `https://sts.googleapis.com/v1/token`), a provider's
   full name as `audience`, an absolute path to a plain-text token file, and
   the `generateAccessToken` URL of a `...@<project>.iam.gserviceaccount.com`
   account. Anything else is refused as "not an external_account credential
   configuration".
5. The pods: the celery worker mounts a projected service account token whose
   audience is `https:` followed by the provider's name, and the
   configuration; the backend mounts the configuration alone, to show the
   email. `GOOGLE_DATA_MANAGER_CREDENTIALS_FILE` is the configuration's path
   in both. The manifests, the Google Cloud names and the way to check the
   exchange by hand are in
   `grooveshop-infrastructure/docs/google-ads.md`.

### Each store

1. The store, in Google Ads: Admin → Access and security → add the service
   account's email as a user of its account, with Standard access (Google's
   [account access set-up](https://developers.google.com/google-ads/api/docs/oauth/service-accounts#account_access_setup);
   a service account cannot have Email only access). The store finds the
   email in its own admin, on the tenant's Marketing tab (read-only,
   `display_google_ads_service_account`, the account the configuration's
   `service_account_impersonation_url` names; no row while the platform has
   no usable configuration). Without this step Google answers 403 for every
   order.
2. The store sends the platform team its customer ID (10 digits, no dashes),
   the manager's customer ID when the account is reached through one, and the
   ID of its purchase action (Goals → Conversions → the one with source
   Website, the one the tag feeds).
3. **Platform staff** check that the account belongs to the store, then set
   the three ids on the tenant's Marketing tab, beside the Google Ads
   conversion ID and labels. A store role cannot set them: they choose which
   Google Ads account receives the store's purchases through the platform's
   one service account (`tenant.role_scopes`). The store sees them read-only,
   so it can tell whether its account is connected.
4. Switch `GOOGLE_ADS_SERVER_PURCHASES_ENABLED` on in the store's settings.

The browser tag is independent of all of it. During the 14-day trial the
server's conversions are reporting only.

## Checking a request by hand

Run it in a celery worker's shell: the worker alone has the projected token
and may impersonate the service account, and in the backend the token request
fails ("the pod has no projected token to exchange").
`google_ads_dm.client.send(body, validate_only=True)` adds `validateOnly` to
the body. Google's reference says of the field: "If `true`, the request is
validated but not executed. Only errors are returned, not results.", and its
send-events guide that "the API runs the same basic validation checks as a
regular request" (the answer is `IngestAnswer`, with Google's `error` when it
refuses). The request is not executed, and Google's request status and diagnostics
exist only for a request sent without `validateOnly`. Neither page says
whether a validate-only answer carries `fieldWarnings`, so do not rely on it.
Build the body with `google_ads_dm.services.build_purchase_body` for a paid
order whose context you hold (a row's `payload` lacks the identifiers).
