"""External services: IndexNow, payments, carriers, Meta and the agent gateway."""

import re
from os import getenv

from django.core.exceptions import ImproperlyConfigured

from settings.env import SYSTEM_ENV

# IndexNow (``indexnow/``): the endpoint the batched notification is posted
# to (the protocol's shared endpoint, which hands the URLs to every
# participating search engine) and how long one POST may take.
INDEXNOW_ENDPOINT = getenv(
    "INDEXNOW_ENDPOINT", "https://api.indexnow.org/indexnow"
)
INDEXNOW_TIMEOUT_SECONDS = int(getenv("INDEXNOW_TIMEOUT_SECONDS", "15"))

# YouTube Data API (``videos.youtube``, docs/youtube-videos.md): the platform's
# one key, for every store. Empty: nothing is known about any video, so a post
# describes none and the storefront opens each on YouTube.
YOUTUBE_DATA_API_KEY = getenv("YOUTUBE_DATA_API_KEY", "")
YOUTUBE_DATA_API_TIMEOUT_SECONDS = int(
    getenv("YOUTUBE_DATA_API_TIMEOUT_SECONDS", "15")
)
# Not an environment variable: YouTube's developer policies (III.E.4) let the
# details be stored for 30 days. A day less for the daily purge that applies
# it, and another for a run that is missed.
YOUTUBE_DETAILS_MAX_AGE_DAYS = 28

# PAYMENT SETTINGS
# Stripe Configuration (dj-stripe format)
# NOTE: there is deliberately NO STRIPE_LIVE_SECRET_KEY /
# STRIPE_TEST_SECRET_KEY / STRIPE_LIVE_MODE / STRIPE_PUBLISHABLE_KEY
# here — the platform-account concept is gone. Every tenant's Stripe
# identity (secret + publishable key) lives ONLY on the ``Tenant`` row
# (see ``src/tenant/credentials.py:stripe_credentials()``), and each
# tenant schema carries its own dj-stripe ``APIKey``/``WebhookEndpoint``
# rows provisioned by ``manage.py bootstrap_stripe`` — those per-schema
# rows are the real key source, not a Django setting. dj-stripe itself
# tolerates the absence of these settings names entirely (verified
# against the installed 2.11.0: every read is a bare
# ``getattr(settings, "...", default)``, never a hard ``hasattr``
# requirement), so there is nothing to define here even as an
# always-empty placeholder.
DJSTRIPE_FOREIGN_KEY_TO_FIELD = "id"
DJSTRIPE_WEBHOOK_VALIDATION = "verify_signature"
# Webhook verification is per-schema: dj-stripe's UUID-routed webhook
# view verifies each delivery against the ``WebhookEndpoint`` ROW secret
# provisioned by ``manage.py bootstrap_stripe``. ``DJSTRIPE_WEBHOOK_SECRET``
# is NOT defined here — dj-stripe 2.11.0 never reads that setting name
# anywhere in its source (confirmed by inspection); it only appears in
# an informational system-check hint string. Fully vestigial — no code
# path depends on it.

# STRIPE_API_VERSION is intentionally NOT set. dj-stripe pins its own
# DEFAULT_STRIPE_API_VERSION to match its Django model schema and uses that
# for ALL Stripe communication, including webhook processing; the dj-stripe
# docs state the value "should not be changed" (api_versions.md). Overriding
# it forces dj-stripe to parse payloads shaped for one API version against
# models built for another, silently corrupting the local Stripe mirror.
# Ops: any manually-created Stripe Dashboard webhook endpoint should use the
# account's current API version so its events match dj-stripe's schema.
STRIPE_WEBHOOK_DEBUG = getenv("STRIPE_WEBHOOK_DEBUG", "false").lower() == "true"

# Viva Wallet Configuration
# Per-merchant identity (merchant ID, API key, OAuth2 client id/secret,
# webhook verification key, source code, live/demo mode) lives ONLY on
# the ``Tenant`` model (see ``src/tenant/credentials.py:viva_wallet_
# credentials()``) — there is no platform-wide env-var fallback. Money
# must never silently route through credentials the operator did not
# explicitly configure for THIS tenant.


# ---------- BoxNow Shipping ----------
# Per-merchant identity (OAuth2 client id/secret, partner ID, warehouse
# ID, notify phone, webhook secret) AND the environment those keys belong
# to (``Tenant.box_now_live_mode``) live ONLY on the ``Tenant`` model (see
# ``src/tenant/credentials.py:box_now_credentials()``) — no platform fallback.
# BoxNow issues separate stage and production keys and each only
# authenticates against its own API, so the platform carries BOTH hosts and
# the tenant's flag picks one (``src/shipping_boxnow/client.py``).
BOXNOW_PRODUCTION_API_BASE_URL = getenv(
    "BOXNOW_PRODUCTION_API_BASE_URL", "https://api-production.boxnow.gr"
)
BOXNOW_PRODUCTION_LOCATION_API_BASE_URL = getenv(
    "BOXNOW_PRODUCTION_LOCATION_API_BASE_URL",
    "https://locationapi-production.boxnow.gr",
)
BOXNOW_STAGE_API_BASE_URL = getenv(
    "BOXNOW_STAGE_API_BASE_URL", "https://api-stage.boxnow.gr"
)
BOXNOW_STAGE_LOCATION_API_BASE_URL = getenv(
    "BOXNOW_STAGE_LOCATION_API_BASE_URL",
    "https://locationapi-stage.boxnow.gr",
)
# Staging mirrors the production tenant rows, so a refresh brings the
# live flag (and the live keys) with it. The deployment named ``staging``
# therefore refuses to talk to the production BoxNow API at all: a stale
# flag fails loudly instead of booking a real parcel.
BOXNOW_LIVE_MODE_ALLOWED = SYSTEM_ENV != "staging"
# Shipping price + free-shipping threshold are NOT Django settings: they are
# `ShippingRate` rows (`shipping.models.rate`), so an admin can retune the
# rate without a redeploy.
BOXNOW_HTTP_TIMEOUT = int(getenv("BOXNOW_HTTP_TIMEOUT", "10"))

# The longest checkout waits for a carrier's catalogue to be resynced when
# an order names a pickup point the catalogue does not hold yet
# (``pickup_points.pickup_point_address``). A full sync can take minutes
# (a carrier client's own retries and timeouts), and the agent gateway
# waits 10 s (its UPSTREAM_TIMEOUT) for the whole order call, so the order
# is refused with ``pickup_point_unknown`` well inside that; the sync goes
# on and the next order finds the point.
PICKUP_POINT_RESYNC_TIMEOUT_SECONDS = int(
    getenv("PICKUP_POINT_RESYNC_TIMEOUT_SECONDS", "5")
)
# The Retry-After of the 503 ``pickup_point_check_unavailable``: the
# pickup point could not be checked because the cache holding the resync
# guard (Redis) is down, which is ours to fix, not the shopper's choice.
PICKUP_POINT_CHECK_RETRY_AFTER_SECONDS = int(
    getenv("PICKUP_POINT_CHECK_RETRY_AFTER_SECONDS", "30")
)
# Seconds after a parcel creation whose outcome is uncertain (a timeout, a
# 5xx: the request may have reached BoxNow) during which an empty lookup by
# ``orderNumber`` does not prove that no parcel exists: BoxNow may still be
# processing the request, or not list its parcel yet. A cancel then refuses
# retryably instead of cancelling locally (#690). On BoxNow's stage a parcel is
# listed at once (docs/order/shipping-boxnow.md); the bound is for a request
# BoxNow goes on with after its answer was given up on, so generous.
BOXNOW_CREATION_SETTLE_SECONDS = int(
    getenv("BOXNOW_CREATION_SETTLE_SECONDS", "600")
)
# How often staff hear, at most, that BoxNow refuses a store's credentials
# while uncertain creations wait for the settle sweep (#712): one alert
# per store per interval, never one per shipment or per run.
BOXNOW_CREDENTIALS_ALERT_INTERVAL_SECONDS = int(
    getenv("BOXNOW_CREDENTIALS_ALERT_INTERVAL_SECONDS", "86400")
)
# A BoxNow 429: how long the store's BoxNow work waits when BoxNow sends no
# usable Retry-After, and the longest wait any Retry-After is held to.
BOXNOW_RATE_LIMIT_DEFAULT_SECONDS = int(
    getenv("BOXNOW_RATE_LIMIT_DEFAULT_SECONDS", "60")
)
BOXNOW_RETRY_AFTER_MAX_SECONDS = int(
    getenv("BOXNOW_RETRY_AFTER_MAX_SECONDS", "900")
)

# BOX NOW's public locker catalogue: the file its own map widget reads
# (https://map.boxnow.gr/config.js names the base and environment). It is
# the only source of a locker's compartment sizes and availability: the
# partner API's destinations carry neither, and its ``requiredSize``
# filter returns the same lockers for every size (measured on production,
# 2026-11-21). BOX NOW documents neither the file nor its shape; it is the
# widget's internals, so the sync validates it strictly and keeps what it
# holds when the shape changes (``shipping_boxnow.catalogue``).
BOXNOW_LOCKER_CATALOGUE_URL = getenv(
    "BOXNOW_LOCKER_CATALOGUE_URL",
    "https://globallockersprod.z28.web.core.windows.net"
    "/PROD/{country}/lockers/all.json",
)
# The catalogue's country path segment, by ISO 3166-1 alpha-2 code (the
# widget's ``codeToCountry.js``). A country not listed has no catalogue.
BOXNOW_LOCKER_CATALOGUE_COUNTRIES = {
    "GR": "greece",
    "CY": "cyprus",
    "BG": "bulgaria",
    "HR": "croatia",
    "SI": "slovenia",
}
BOXNOW_LOCKER_CATALOGUE_MAX_BYTES = int(
    getenv("BOXNOW_LOCKER_CATALOGUE_MAX_BYTES", str(8 * 1024 * 1024))
)
# How long a store keeps the last catalogue it applied, to size the lockers
# a partner sync creates before the next hourly run
# (``shipping_boxnow.catalogue.apply_remembered_catalogues``): three
# missed runs, after which a new locker waits for the next good one.
BOXNOW_LOCKER_CATALOGUE_KEEP_SECONDS = int(
    getenv("BOXNOW_LOCKER_CATALOGUE_KEEP_SECONDS", str(3 * 60 * 60))
)
# A locker whose catalogue ``probability`` is below this is shown with the
# "limited availability" marker. Source: BOX NOW's widget, which marks a
# locker available from 0.87 (its ``acceptLocker.js``).
BOXNOW_LIMITED_AVAILABILITY_BELOW = float(
    getenv("BOXNOW_LIMITED_AVAILABILITY_BELOW", "0.87")
)
# The partner list churns about 3% a day (62 rows left and 48 joined in
# 14 hours, production 2026-11-21), so one absence withdraws nothing. A
# locker is deactivated after this many daily syncs in a row without it:
# about 48 hours at the daily 02:00 sync (``sync-boxnow-lockers``). Derive
# it again when that cadence changes.
BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION = int(
    getenv("BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION", "3")
)
# A partner list smaller than this fraction of the active lockers is an
# error response, not a withdrawal of the rest: the sync logs it and
# touches nothing, counters included.
BOXNOW_LOCKER_SYNC_MIN_FRACTION = float(
    getenv("BOXNOW_LOCKER_SYNC_MIN_FRACTION", "0.5")
)

# ---------- ACS Shipping ----------
# Per-merchant identity (API key, Company_*/User_* credentials, billing
# code, station origin) lives ONLY on the ``Tenant`` model (see
# ``src/tenant/credentials.py:acs_credentials()``) — no platform fallback.
# Only transport/platform config (base URL, timeout, stale-shipment
# threshold) stays here — which countries ACS ships to is now a
# per-tenant ``ShippingRate`` question, not a platform one.
ACS_API_BASE_URL = getenv(
    "ACS_API_BASE_URL",
    "https://webservices.acscourier.net/ACSRestServices/api/ACSAutoRest",
)
ACS_HTTP_TIMEOUT = int(getenv("ACS_HTTP_TIMEOUT", "15"))
# Requests in flight per ACS account across every pod
# (``src/shipping_acs/concurrency.py``). ACS answers 406 to overlapping calls
# and publishes no figure, so the default is our own measurement: 10 days
# of production logs (2026-10-11 to 10-20), each tracking task against how
# many ACS tasks were in flight at its start, gave a rejection rate of 0.9%
# at 1, 2.0% at 2, 3.6% at 3, 7.9% at 6, 17% at 8 and 19-50% at 9 or more
# (table in ``docs/order/shipping-acs.md``). 2 halves the rate against 3; with
# the reserve below the polls run one at a time and still finish inside
# their tick, see the spacing.
ACS_MAX_CONCURRENT_REQUESTS = int(getenv("ACS_MAX_CONCURRENT_REQUESTS", "2"))
# How long a call waits for a free slot before it raises AcsRetryableError:
# a tracking poll then waits for the next run, any other call is retried
# through Celery.
ACS_SLOT_WAIT_SECONDS = int(getenv("ACS_SLOT_WAIT_SECONDS", "10"))
# Slots the background tracking polls may NOT take, so a shopper's call
# (checkout price quote, address validation) always finds one free instead
# of waiting behind the batch. Polls then run on the remaining slots only.
ACS_INTERACTIVE_RESERVED_SLOTS = int(
    getenv("ACS_INTERACTIVE_RESERVED_SLOTS", "1")
)
if not 0 <= ACS_INTERACTIVE_RESERVED_SLOTS < ACS_MAX_CONCURRENT_REQUESTS:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "ACS_INTERACTIVE_RESERVED_SLOTS must leave the polls at least one "
        "of ACS_MAX_CONCURRENT_REQUESTS slots."
    )
ACS_POLL_SLOTS = ACS_MAX_CONCURRENT_REQUESTS - ACS_INTERACTIVE_RESERVED_SLOTS
# Measured mean duration of one ``poll_acs_tracking_one`` (two ACS calls).
# Production, 2026-11-19 to 12-03, 3,584 tracking calls: a mean of 1.5 to
# 1.8 s a call (it was about 1 s in October, when this was 2.0), so 3.5 s a
# poll. The poll slots serve ``poll slots / duration`` polls a second, so
# the batch dispatches one every ``duration / poll slots`` seconds (3.5 s at
# the defaults) and no more than fit before the next run
# (``shipping_acs.poll_schedule.batch_capacity``). Re-measure from
# ``AcsApiCall.duration_ms`` when polls start waiting out their slot.
ACS_POLL_AVERAGE_TASK_SECONDS = float(
    getenv("ACS_POLL_AVERAGE_TASK_SECONDS", "3.5")
)
ACS_POLL_DISPATCH_SPACING_SECONDS = (
    ACS_POLL_AVERAGE_TASK_SECONDS / ACS_POLL_SLOTS
)
# ACS knows a voucher only from the parcel's first scan, and answers "no
# such shipment" until then. Production, every shipment to 2026-12-03: the
# first event came a median 6.4 h after the voucher, 28 h at the 90th
# percentile, 106 h at most. A voucher ACS does not know is asked again
# after this fraction (1 / divisor) of the time it has not known it: every
# 15 minutes for its first 3 hours, hourly at half a day, every 2 hours at
# a day, never less often than the maximum below.
ACS_UNKNOWN_VOUCHER_BACKOFF_DIVISOR = int(
    getenv("ACS_UNKNOWN_VOUCHER_BACKOFF_DIVISOR", "12")
)
ACS_UNKNOWN_VOUCHER_MAX_POLL_INTERVAL_MINUTES = int(
    getenv("ACS_UNKNOWN_VOUCHER_MAX_POLL_INTERVAL_MINUTES", "360")
)
# Read timeout of the nightly ``Acs_Stations`` download, a large answer no
# shopper waits for. Production, 2026-11-26 to 12-03: the calls that
# answered took 5 to 22 s, and the first one of 5 nights of 8 hit the 15 s
# ``ACS_HTTP_TIMEOUT``. The slot lease follows it
# (``client.worst_case_request_seconds``).
ACS_STATIONS_HTTP_TIMEOUT = int(getenv("ACS_STATIONS_HTTP_TIMEOUT", "45"))
# Days without a tracking event before a non-terminal shipment is
# reported by check_stale_acs_shipments to the store's operators
# (platform ADMINS only as a fallback).
ACS_STALE_SHIPMENT_DAYS = int(getenv("ACS_STALE_SHIPMENT_DAYS", "3"))
# A voucher request that ends with an unknown outcome holds the store's
# further voucher requests (``shipping_acs.voucher_hold``): ACS is failing
# and each request sent would be one more order to check at its portal.
# Seconds after the last lost answer before ACS is asked whether it answers
# again; every first request that fails too doubles the wait, up to the cap.
ACS_VOUCHER_HOLD_RETRY_SECONDS = int(
    getenv("ACS_VOUCHER_HOLD_RETRY_SECONDS", "300")
)
ACS_VOUCHER_HOLD_RETRY_MAX_SECONDS = int(
    getenv("ACS_VOUCHER_HOLD_RETRY_MAX_SECONDS", "3600")
)
# Days an ``AcsApiCall`` history row is kept (request/response of every
# ACS call, recipient details included) before the retention sweep
# deletes it.
ACS_API_CALL_RETENTION_DAYS = int(getenv("ACS_API_CALL_RETENTION_DAYS", "90"))
# Days a SUCCESSFUL tracking read (``ACS_Trackingsummary`` and
# ``ACS_TrackingDetails``, the 15-minute poll: 85% of the rows) is kept.
# Nothing is written to ACS by it and a failure keeps the full period
# above, so a short period costs no evidence.
ACS_API_CALL_POLL_RETENTION_DAYS = int(
    getenv("ACS_API_CALL_POLL_RETENTION_DAYS", "14")
)
# Days a carrier's tracking checkpoints (``AcsTrackingEvent``,
# ``BoxNowParcelEvent``) are kept once the shipment is in a terminal
# state. Long enough for a delivery dispute or a returned-parcel claim.
CARRIER_TRACKING_EVENT_RETENTION_DAYS = int(
    getenv("CARRIER_TRACKING_EVENT_RETENTION_DAYS", "730")
)
# The daily sweep of erased orders (``order.privacy.erase_late_carrier_data``)
# clears the carrier records of an order erased, or written about by a
# carrier, within this many days: a parcel still moving when its buyer is
# erased goes on being tracked, delivered and paid out, and each of those
# writes the recipient's details again. Longer than any gap between two
# daily runs, so no write is missed while the scheduler is down a few days.
ERASURE_CARRIER_SWEEP_LOOKBACK_DAYS = int(
    getenv("ERASURE_CARRIER_SWEEP_LOOKBACK_DAYS", "7")
)
# A BoxNow webhook event whose signed time is older than this is ignored.
# The ``BoxNowParcelEvent`` rows are the replay guard, so the window must
# end before the sweep above can delete a row an event could still meet.
BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS = int(
    getenv("BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS", "90")
)
if BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS >= CARRIER_TRACKING_EVENT_RETENTION_DAYS:
    raise ImproperlyConfigured(
        "BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS "
        f"({BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS}) must be shorter than "
        "CARRIER_TRACKING_EVENT_RETENTION_DAYS "
        f"({CARRIER_TRACKING_EVENT_RETENTION_DAYS}): the replay guard rows "
        "must outlive the events the guard admits."
    )
# Days after a COD parcel is DELIVERED before an absent payout is reported
# as overdue: in the nightly ACS email, and, for every courier, in the
# store's list of cash it has not got (``order.payments.cash_not_received``).
# ACS's measured remittance lag is ~4 days, so 10 leaves headroom and fires
# only on genuinely stuck money. Nothing else watches these: the tracking
# poll and the stale-shipment alert both exclude terminal shipment states,
# which a delivered parcel is.
ACS_COD_REMITTANCE_ALERT_DAYS = int(
    getenv("ACS_COD_REMITTANCE_ALERT_DAYS", "10")
)
# Pricing AND the countries ACS ships to live in ``shipping.ShippingRate``
# rows now, not here or in ``extra_settings`` — an admin adds a rate to
# add a country, and retunes price/threshold on the same row, no
# redeploy either way. The master on/off switch is still the
# ShippingProvider.is_active flag — see Phase 0
# (src/shipping/migrations/0002_seed_providers.py).

# ---------- Meta Conversions API ----------
# Days a ``MetaCapiEventLog`` delivery row (status, trace id) is kept.
META_CAPI_EVENT_LOG_RETENTION_DAYS = int(
    getenv("META_CAPI_EVENT_LOG_RETENTION_DAYS", "90")
)
# Pixel ID / dataset ID and the access token are per-tenant secrets —
# they live ONLY on the ``Tenant`` model (see ``src/tenant/credentials.py:
# tenant_meta_pixel_id()`` / ``tenant_meta_capi_access_token()``), no
# platform fallback. The storefront gets pixel IDs from the tenant
# config (``TenantConfigSerializer``). ``META_CAPI_ENABLED`` in
# extra_settings.Setting is the master kill switch — flipping it False
# stops the Celery dispatcher from posting to Meta without any code
# changes (lets ops shut traffic off during an incident).
# Optional Meta-issued code that flags every event as a test event.
# Set during integration testing so events surface under "Test Events"
# in Events Manager instead of polluting prod attribution. Empty in
# production.
META_CAPI_TEST_EVENT_CODE = getenv("META_CAPI_TEST_EVENT_CODE", "")
# Identifier sent on every CAPI request via ``partner_agent`` so Meta
# can attribute support requests to this integration.
META_CAPI_PARTNER_AGENT = getenv(
    "META_CAPI_PARTNER_AGENT", "grooveshop-django-capi-1.0"
)
# Seconds the connect and each read of a CAPI request may take. The event's
# lock is held across the request (``meta_capi.tasks._dispatch``), and a copy
# waiting on it gives up at the session's ``statement_timeout`` (30 s), so a
# request must end well before that.
META_CAPI_TIMEOUT_SECONDS = float(getenv("META_CAPI_TIMEOUT_SECONDS", "10"))

# ---------- Google Analytics 4 Measurement Protocol ----------
# Days a ``Ga4MpEventLog`` row (one per order: sent, failed or skipped) is
# kept. Never below ``DEFERRED_DISPATCH_RETENTION_DAYS`` (``ga4_mp.checks``).
GA4_MP_EVENT_LOG_RETENTION_DAYS = int(
    getenv("GA4_MP_EVENT_LOG_RETENTION_DAYS", "90")
)
# The collection endpoint of Google's EU region (``region1``, the one for
# stores whose shoppers are in the EU). The validation endpoint
# (``/debug/mp/collect``, which answers what is wrong with a payload and
# records nothing) is on the same host: ``docs/ga4-measurement-protocol.md``.
GA4_MP_ENDPOINT = getenv(
    "GA4_MP_ENDPOINT", "https://region1.google-analytics.com/mp/collect"
)
# Seconds the connect and each read of a collection request may take. The
# order's lock is held across the request (``ga4_mp.tasks``), and a copy
# waiting on it gives up at the session's ``statement_timeout`` (30 s).
GA4_MP_TIMEOUT_SECONDS = float(getenv("GA4_MP_TIMEOUT_SECONDS", "10"))
# Google drops an event whose ``timestamp_micros`` is older than 72 hours
# (``docs/ga4-measurement-protocol.md``): an order paid longer ago than this
# is not sent.
GA4_MP_MAX_EVENT_AGE_HOURS = int(getenv("GA4_MP_MAX_EVENT_AGE_HOURS", "72"))

# ---------- Google Ads Data Manager API (server-side purchases) ----------
# The path of the platform's credential configuration (Google's
# ``external_account`` format, not a secret): Workload Identity Federation
# from the cluster to the platform's one Google Cloud service account, which
# has no key. Each store adds the account's email as a user of its own
# Google Ads account (``docs/google-ads-data-manager.md``). Empty (the
# default) turns the feature off for every store. A platform setting, not a
# store's: the stores' own ids are on ``Tenant``.
GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = getenv(
    "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE", ""
)
# The OAuth scope the access token is requested for. Fixed by Google
# (https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events).
GOOGLE_DATA_MANAGER_SCOPE = "https://www.googleapis.com/auth/datamanager"
GOOGLE_DATA_MANAGER_INGEST_ENDPOINT = getenv(
    "GOOGLE_DATA_MANAGER_INGEST_ENDPOINT",
    "https://datamanager.googleapis.com/v1/events:ingest",
)
# Seconds the connect and each read of an ingest request or of the token
# refresh may take. The order's lock is held across the request
# (``google_ads_dm.tasks``), and a copy waiting on it gives up at the
# session's ``statement_timeout`` (30 s).
GOOGLE_ADS_DM_TIMEOUT_SECONDS = float(
    getenv("GOOGLE_ADS_DM_TIMEOUT_SECONDS", "10")
)
# Days a ``GoogleAdsDmEventLog`` row (one per order) is kept. Never below
# ``DEFERRED_DISPATCH_RETENTION_DAYS`` (``google_ads_dm.checks``).
GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS = int(
    getenv("GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS", "90")
)

# ---------- Agent gateway (grooveshop-agent-gateway) ----------
# Cluster-internal base URL of the agent gateway service. Empty (the
# default) means the agent surface is off: no agent order event is
# recorded and the gateway-aware cart throttle behaves like a plain anon
# throttle.
AGENT_GATEWAY_INTERNAL_URL = getenv("AGENT_GATEWAY_INTERNAL_URL", "")
# Shared secret between Django and the gateway, used in BOTH directions:
# sent as ``X-Internal-Token`` with order events and verified against
# the gateway's ``X-Internal-Gateway`` header on inbound cart mutations.
# Must equal the gateway's ``INTERNAL_EVENTS_SECRET`` env value.
AGENT_GATEWAY_INTERNAL_SECRET = getenv("AGENT_GATEWAY_INTERNAL_SECRET", "")

# Per-request timeout for the other calls to the gateway (the catalogue
# feed invalidation, ``core.cache.gateway``). Order events have their own.
AGENT_GATEWAY_HTTP_TIMEOUT = int(getenv("AGENT_GATEWAY_HTTP_TIMEOUT", "5"))
# The order events owed to the gateway (``agent.AgentOrderEvent``,
# ``docs/agent-order-events.md``). An event is attempted at most
# MAX_ATTEMPTS times; after failed attempt n the next waits
# BACKOFF_SECONDS * 2**(n-1), at most BACKOFF_CAP_SECONDS, varied by
# +/- BACKOFF_JITTER of itself. The defaults make 10 attempts over about
# 2.8 days (Standard Webhooks' schedule spans about 3). A retryable answer
# with a Retry-After waits what it asks, at least RETRY_AFTER_MIN_SECONDS
# and at most RETRY_AFTER_CAP_SECONDS. Each call waits CONNECT_TIMEOUT to
# connect and READ_TIMEOUT for the answer: the gateway delivers to the
# platform within the call and bounds its answer at 25 s. The sweep
# attempts at most SWEEP_BATCH events per store and run, and takes no new
# event once a run has spent SWEEP_BUDGET_SECONDS; budget + connect + read
# stays under the minute between runs (tests/unit/agent). A delivered or
# failed event is deleted RETENTION_DAYS after it finished.
AGENT_ORDER_EVENT_MAX_ATTEMPTS = int(
    getenv("AGENT_ORDER_EVENT_MAX_ATTEMPTS", "10")
)
AGENT_ORDER_EVENT_BACKOFF_SECONDS = int(
    getenv("AGENT_ORDER_EVENT_BACKOFF_SECONDS", "600")
)
AGENT_ORDER_EVENT_BACKOFF_CAP_SECONDS = int(
    getenv("AGENT_ORDER_EVENT_BACKOFF_CAP_SECONDS", "86400")
)
AGENT_ORDER_EVENT_BACKOFF_JITTER = float(
    getenv("AGENT_ORDER_EVENT_BACKOFF_JITTER", "0.1")
)
AGENT_ORDER_EVENT_RETRY_AFTER_MIN_SECONDS = int(
    getenv("AGENT_ORDER_EVENT_RETRY_AFTER_MIN_SECONDS", "30")
)
AGENT_ORDER_EVENT_RETRY_AFTER_CAP_SECONDS = int(
    getenv("AGENT_ORDER_EVENT_RETRY_AFTER_CAP_SECONDS", "3600")
)
AGENT_ORDER_EVENT_CONNECT_TIMEOUT = float(
    getenv("AGENT_ORDER_EVENT_CONNECT_TIMEOUT", "3")
)
AGENT_ORDER_EVENT_READ_TIMEOUT = float(
    getenv("AGENT_ORDER_EVENT_READ_TIMEOUT", "30")
)
AGENT_ORDER_EVENT_SWEEP_BATCH = int(
    getenv("AGENT_ORDER_EVENT_SWEEP_BATCH", "100")
)
AGENT_ORDER_EVENT_SWEEP_BUDGET_SECONDS = float(
    getenv("AGENT_ORDER_EVENT_SWEEP_BUDGET_SECONDS", "25")
)
AGENT_ORDER_EVENT_RETENTION_DAYS = int(
    getenv("AGENT_ORDER_EVENT_RETENTION_DAYS", "30")
)

# Web push (``notification.web_push``, docs/web-push.md). A browser names the
# address it is written to, so only these hosts are ever called: a name is
# itself alone, one with a leading dot is every name below it.
# ``jmt17.google.com`` is what Chrome Beta, Dev and Canary and Chromium name
# (Chromium, ``components/push_messaging``: ``GetGcmEndpointForChannel`` gives
# every channel but stable ``kPushMessagingStagingGcmEndpoint``).
PUSH_SERVICE_HOSTS = tuple(
    name.strip().lower()
    for name in getenv(
        "PUSH_SERVICE_HOSTS",
        "fcm.googleapis.com,jmt17.google.com,updates.push.services.mozilla.com,.push.apple.com,.notify.windows.com",
    ).split(",")
    if name.strip()
)
if not PUSH_SERVICE_HOSTS or not all(
    re.fullmatch(r"\.?[a-z0-9-]+(?:\.[a-z0-9-]+)+", name)
    for name in PUSH_SERVICE_HOSTS
):
    raise ImproperlyConfigured(
        "PUSH_SERVICE_HOSTS takes host names, a leading dot for subdomains"
    )
PUSH_DEVICES_PER_ACCOUNT = int(getenv("PUSH_DEVICES_PER_ACCOUNT", "10"))
if PUSH_DEVICES_PER_ACCOUNT < 1:
    raise ImproperlyConfigured("PUSH_DEVICES_PER_ACCOUNT must be positive")
PUSH_TIMEOUT = (
    float(getenv("PUSH_CONNECT_TIMEOUT_SECONDS", "3")),
    float(getenv("PUSH_READ_TIMEOUT_SECONDS", "10")),
)
PUSH_TTL_SECONDS = int(getenv("PUSH_TTL_SECONDS", "86400"))
PUSH_URGENCY = getenv("PUSH_URGENCY", "normal")
if not all(0 < timeout < float("inf") for timeout in PUSH_TIMEOUT):
    raise ImproperlyConfigured("Push timeouts must be finite and positive")
if PUSH_TTL_SECONDS < 0:
    raise ImproperlyConfigured("PUSH_TTL_SECONDS cannot be negative")
if PUSH_URGENCY not in {"very-low", "low", "normal", "high"}:
    raise ImproperlyConfigured("Invalid PUSH_URGENCY")
# The timeouts above bound each wait for bytes, not the whole answer: the
# task's limits end a service that trickles one a byte at a time.
PUSH_TASK_SOFT_TIME_LIMIT = sum(PUSH_TIMEOUT) * 2
PUSH_TASK_TIME_LIMIT = sum(PUSH_TIMEOUT) * 3
