"""The domain apps' own limits, windows and retention periods."""

from datetime import date
from os import getenv

from django.core.exceptions import ImproperlyConfigured

# Store-edited texts (``texts``). The catalogue of editable texts and the
# check of a store-written one are the storefront's, asked over
# ``NUXT_INTERNAL_BASE_URL`` (``texts.storefront``).
#
# The longest a store's replacement may be. The storefront's own bound is
# 2000 and its longest default under 400, so this is tighter than the
# first and leaves room over the second.
TEXTS_MAX_VALUE_LENGTH = int(getenv("TEXTS_MAX_VALUE_LENGTH", "1000"))
# Seconds a process trusts its copy of the catalogue before it asks the
# storefront whether the build changed (a conditional request, so an
# unchanged catalogue answers 304 with no body).
TEXTS_CATALOGUE_REVALIDATE_SECONDS = int(
    getenv("TEXTS_CATALOGUE_REVALIDATE_SECONDS", "60")
)
# Seconds to wait for the storefront when listing or validating texts.
TEXTS_STOREFRONT_TIMEOUT_SECONDS = float(
    getenv("TEXTS_STOREFRONT_TIMEOUT_SECONDS", "5")
)
# How long a store's overrides for one language are kept (they are also
# keyed by the store's cache generation, so a save moves them at once).
TEXTS_OVERRIDES_CACHE_SECONDS = int(
    getenv("TEXTS_OVERRIDES_CACHE_SECONDS", "3600")
)

# A store's redirects (``redirects``): how many it may have, and how long the
# map the storefront reads is kept (it is also keyed by the store's cache
# generation, so a save moves it at once).
REDIRECTS_MAX_PER_STORE = int(getenv("REDIRECTS_MAX_PER_STORE", "5000"))
REDIRECTS_MAP_CACHE_SECONDS = int(getenv("REDIRECTS_MAP_CACHE_SECONDS", "3600"))

# What a catalogue file may hold to be imported (``product.catalogue``). The
# unpacked size is what an XLSX, a zip, grows to when it is read.
CATALOGUE_IMPORT_MAX_BYTES = int(
    getenv("CATALOGUE_IMPORT_MAX_BYTES", str(20 * 1024 * 1024))
)
CATALOGUE_IMPORT_MAX_UNPACKED_BYTES = int(
    getenv("CATALOGUE_IMPORT_MAX_UNPACKED_BYTES", str(100 * 1024 * 1024))
)
# XML takes up to a hundred times its size once it is parsed, so what is
# parsed in one piece has limits of its own: a part that is not a sheet (the
# formats); a row, by its size and by its elements and attributes (a whole row
# of formatted empty cells has 49,152); and the texts of the cells, by their
# size and their number, which are held while the file is read.
CATALOGUE_IMPORT_MAX_PART_BYTES = int(
    getenv("CATALOGUE_IMPORT_MAX_PART_BYTES", str(1024 * 1024))
)
CATALOGUE_IMPORT_MAX_ROW_BYTES = int(
    getenv("CATALOGUE_IMPORT_MAX_ROW_BYTES", str(4 * 1024 * 1024))
)
CATALOGUE_IMPORT_MAX_ROW_MARKS = int(
    getenv("CATALOGUE_IMPORT_MAX_ROW_MARKS", "100000")
)
CATALOGUE_IMPORT_MAX_STRINGS_BYTES = int(
    getenv("CATALOGUE_IMPORT_MAX_STRINGS_BYTES", str(60 * 1024 * 1024))
)
CATALOGUE_IMPORT_MAX_STRINGS = int(
    getenv("CATALOGUE_IMPORT_MAX_STRINGS", "1000000")
)
# And whatever a file holds, its check takes no more than this: the workers of
# a pod share its memory, and one that is over takes them all with it.
CATALOGUE_IMPORT_MAX_MEMORY_BYTES = int(
    getenv("CATALOGUE_IMPORT_MAX_MEMORY_BYTES", str(400 * 1024 * 1024))
)
# The brands, tags, categories, attributes and values one file may create. Every
# later import and export reads all of the store's. A file of 20,000 ordinary
# products needed 4,806.
CATALOGUE_IMPORT_MAX_NEW_NAMES = int(
    getenv("CATALOGUE_IMPORT_MAX_NEW_NAMES", "10000")
)
# The pictures an import may fetch: for one row, for one file, and all that it
# may download for them. Then how many are fetched at once, from one site
# too: a merchant's supplier is not to be flooded.
CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW = int(
    getenv("CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW", "10")
)
CATALOGUE_IMPORT_MAX_PICTURES = int(
    getenv("CATALOGUE_IMPORT_MAX_PICTURES", "20000")
)
CATALOGUE_IMPORT_MAX_PICTURES_BYTES = int(
    getenv("CATALOGUE_IMPORT_MAX_PICTURES_BYTES", str(2 * 1024**3))
)
CATALOGUE_IMPORT_PICTURES_AT_ONCE = int(
    getenv("CATALOGUE_IMPORT_PICTURES_AT_ONCE", "4")
)
CATALOGUE_IMPORT_PICTURES_AT_ONCE_OF_SITE = int(
    getenv("CATALOGUE_IMPORT_PICTURES_AT_ONCE_OF_SITE", "2")
)
# Every store's pictures are on one volume. With less of it free than this, in
# percent, an import stores no more of them.
CATALOGUE_IMPORT_MIN_FREE_PERCENT = float(
    getenv("CATALOGUE_IMPORT_MIN_FREE_PERCENT", "15")
)
CATALOGUE_IMPORT_MAX_ROWS = int(getenv("CATALOGUE_IMPORT_MAX_ROWS", "20000"))
CATALOGUE_IMPORT_MAX_COLUMNS = int(
    getenv("CATALOGUE_IMPORT_MAX_COLUMNS", "200")
)

# The storefront page builder (``builder``). Like the texts, the catalogue
# of blocks and their settings schemas is the storefront's, asked over
# ``NUXT_INTERNAL_BASE_URL`` (``builder.storefront``).
#
# Seconds a process trusts its copy of the catalogue before it asks the
# storefront whether the build changed (a conditional request).
BUILDER_CATALOGUE_REVALIDATE_SECONDS = int(
    getenv("BUILDER_CATALOGUE_REVALIDATE_SECONDS", "60")
)
# Seconds to wait for the storefront when fetching the catalogue.
BUILDER_STOREFRONT_TIMEOUT_SECONDS = float(
    getenv("BUILDER_STOREFRONT_TIMEOUT_SECONDS", "5")
)
# Limits a save is refused beyond. A block's own ``limits`` in the
# catalogue can only tighten them. A table holds 50 rows and 8 columns, the
# most any block of the catalogue asks for.
BUILDER_MAX_SECTIONS_PER_DOCUMENT = int(
    getenv("BUILDER_MAX_SECTIONS_PER_DOCUMENT", "40")
)
BUILDER_MAX_BLOCKS_PER_NODE = int(getenv("BUILDER_MAX_BLOCKS_PER_NODE", "60"))
# The furthest back a "last N days" window may reach (blog trending, review
# and cart filters): a larger value is a 400, not a date that cannot exist.
MAX_WINDOW_DAYS = int(getenv("MAX_WINDOW_DAYS", "36500"))
# Ids a single ``builder/link-targets`` call resolves, per kind.
BUILDER_LINK_TARGETS_MAX_IDS = int(
    getenv("BUILDER_LINK_TARGETS_MAX_IDS", "100")
)
# Working copies one ``builder/preview/resolve`` call may carry.
BUILDER_PREVIEW_MAX_DOCUMENTS = int(
    getenv("BUILDER_PREVIEW_MAX_DOCUMENTS", "10")
)
# The editor's link picker (``builder/link-search``): results per kind, and
# the shortest query that searches (a shorter one answers an empty list).
BUILDER_LINK_SEARCH_LIMIT = int(getenv("BUILDER_LINK_SEARCH_LIMIT", "20"))
BUILDER_LINK_SEARCH_MIN_CHARS = int(
    getenv("BUILDER_LINK_SEARCH_MIN_CHARS", "2")
)
# Store brain retrieval (``builder/brain/*``, ``builder.page_text``).
# Maximum hits ``builder/brain/search`` may return in one call.
BUILDER_BRAIN_SEARCH_MAX_LIMIT = int(
    getenv("BUILDER_BRAIN_SEARCH_MAX_LIMIT", "10")
)
# Shortest ``builder/brain/search`` query that hits Meilisearch.
BUILDER_BRAIN_SEARCH_MIN_CHARS = int(
    getenv("BUILDER_BRAIN_SEARCH_MIN_CHARS", "2")
)
# Maximum characters in a brain search snippet or review excerpt.
BUILDER_BRAIN_SNIPPET_CHARS = int(getenv("BUILDER_BRAIN_SNIPPET_CHARS", "300"))
# Maximum review excerpts ``builder/brain/reviews`` returns.
BUILDER_BRAIN_REVIEW_EXCERPTS = int(
    getenv("BUILDER_BRAIN_REVIEW_EXCERPTS", "8")
)
# Maximum characters stored in one ``BuilderPageText.body``.
BUILDER_PAGE_TEXT_MAX_CHARS = int(
    getenv("BUILDER_PAGE_TEXT_MAX_CHARS", "20000")
)
# Share-preview links (``builder.preview_links``): how long one opens, and
# how many may be open at once.
BUILDER_PREVIEW_LINK_TTL_SECONDS = int(
    getenv("BUILDER_PREVIEW_LINK_TTL_SECONDS", str(7 * 24 * 60 * 60))
)
BUILDER_MAX_PREVIEW_LINKS = int(getenv("BUILDER_MAX_PREVIEW_LINKS", "50"))
# The links AI apps make: how many may be open at once (counted apart from
# people's) and how long one opens (its person looks at it now).
BUILDER_MAX_AGENT_PREVIEW_LINKS = int(
    getenv("BUILDER_MAX_AGENT_PREVIEW_LINKS", "5")
)
BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS = int(
    getenv("BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS", "3600")
)
# Who else has a document open (``builder/presence``): how long a heartbeat
# keeps someone listed, how long an AI app stays listed after a draft write
# or a heartbeat (an app need not send a heartbeat, though one it sends
# counts too), and how many documents one heartbeat may name.
BUILDER_PRESENCE_TTL_SECONDS = int(getenv("BUILDER_PRESENCE_TTL_SECONDS", "45"))
BUILDER_AGENT_PRESENCE_TTL_SECONDS = int(
    getenv("BUILDER_AGENT_PRESENCE_TTL_SECONDS", "180")
)
BUILDER_PRESENCE_MAX_DOCUMENTS = int(
    getenv("BUILDER_PRESENCE_MAX_DOCUMENTS", "20")
)
# A contact attachment still PENDING after this many minutes had its scan
# lost (``contact.tasks.rescan_pending_attachments``); the sweep queues at
# most this many per store and run.
CONTACT_SCAN_PENDING_AFTER_MINUTES = int(
    getenv("CONTACT_SCAN_PENDING_AFTER_MINUTES", "15")
)
CONTACT_SCAN_SWEEP_BATCH = int(getenv("CONTACT_SCAN_SWEEP_BATCH", "200"))
# A receipt whose business with myDATA is unfinished (issued while it could
# not be reached, or of an order canceled before its parcel left;
# ``order.tasks.retry_receipts_with_mydata``) is taken up again once this
# many minutes passed since it was last touched (its own tasks retry for
# about ten), at most this many of each kind per store and run.
MYDATA_RETRY_AFTER_MINUTES = int(getenv("MYDATA_RETRY_AFTER_MINUTES", "15"))
MYDATA_RETRY_SWEEP_BATCH = int(getenv("MYDATA_RETRY_SWEEP_BATCH", "100"))
# AADE answers a CancelInvoice sent right after a document's registration
# with 301 ("not found") until the cancel can see it (seconds, in the
# sandbox). Within this many minutes of the registration
# (``mydata_confirmed_at``) a 301 is retried as no answer; after them AADE
# does not hold that MARK for the credentials asking, and it is a refusal
# (``order.accounting.mydata.service.cancel_document``). Shorter than the
# admin cancel's own retries (3 x 300 s), so that path records it too.
MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES = int(
    getenv("MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES", "10")
)
# How long the platform asks AADE by itself about a cancel that got no answer
# (``order.tasks.decide_unanswered_cancel``). One whose document AADE does not
# show the store is held for staff that long after the first question that
# failed, and one that AADE answered 251 for ("already cancelled") counts as
# canceled without its mark that long after the cancel was sent.
MYDATA_CANCEL_ASK_HOURS = int(getenv("MYDATA_CANCEL_ASK_HOURS", "24"))
# How long a claim that keeps two AADE calls about one document apart is
# held: the settle of a canceled order's receipt, the staff cancel of any
# document, the send of a return receipt and closing its movement. Each makes
# a call and its lookups, each bounded by the store's
# MYDATA_REQUEST_TIMEOUT_SECONDS. A worker that dies holding one frees it
# after this long.
MYDATA_SETTLE_CLAIM_SECONDS = int(getenv("MYDATA_SETTLE_CLAIM_SECONDS", "300"))
# The first day a parcel that comes back undelivered owes AADE a quantity
# receipt (10.2): phase B1 of the digital movement, compulsory from
# 1 April 2027 (Α.1310/2026). Sending one is optional before it, so nothing
# is owed and the platform sends none. An earlier date is for a deployment
# that tests against the sandbox.
MYDATA_RETURN_RECEIPTS_FROM = date.fromisoformat(
    getenv("MYDATA_RETURN_RECEIPTS_FROM", "2027-04-01")
)
# AADE closes the movement of a returned parcel only once its courier
# declared the failed delivery. Until then it is asked again this often, and
# a movement still open this long after its return receipt was registered
# shows on the dashboard.
MYDATA_RETURN_CLOSE_RETRY_HOURS = int(
    getenv("MYDATA_RETURN_CLOSE_RETRY_HOURS", "6")
)
MYDATA_RETURN_CLOSE_OVERDUE_HOURS = int(
    getenv("MYDATA_RETURN_CLOSE_OVERDUE_HOURS", "24")
)
# How long a parcel that should come back is still followed after its order
# is over: ACS's from the order's last status, BOX NOW's that nobody
# collected from its last event.
RETURNED_PARCEL_WATCH_DAYS = int(getenv("RETURNED_PARCEL_WATCH_DAYS", "60"))
# How often the carrier is asked about a parcel on its way back to the store.
RETURNING_PARCEL_POLL_HOURS = int(getenv("RETURNING_PARCEL_POLL_HOURS", "6"))
# A parcel on its way back should be in the store this many days after its
# carrier's last event. One that is not reported back by then is shown to staff.
RETURNING_PARCEL_OVERDUE_DAYS = int(
    getenv("RETURNING_PARCEL_OVERDUE_DAYS", "10")
)
# The review reminder (``order.tasks.send_review_request_emails``) runs
# daily: an order delivered up to this many days earlier than its due day
# is still reminded, so a run that did not happen costs nothing.
REVIEW_REQUEST_CATCH_UP_DAYS = int(getenv("REVIEW_REQUEST_CATCH_UP_DAYS", "3"))

# Distinct products, across all stores. Quantities are checked separately.
CART_MAX_LINES = 100
# The units one write may ask of one product: an add, a line raised to more.
CART_MAX_LINE_QUANTITY = 999

# The checkout reminders (``order.tasks.send_checkout_abandonment_emails``)
# run hourly: a step is still sent up to this many hours after it was due, so
# a run that did not happen costs nothing and an old cart is never mailed. The
# email about a guest's consent tells them the last day by it: raising it breaks
# what the guests of the last days were told.
CHECKOUT_REMINDER_CATCH_UP_HOURS = int(
    getenv("CHECKOUT_REMINDER_CATCH_UP_HOURS", "24")
)
# A guest who ticked the checkout's reminder box is first told so by email
# (``cart.consent_notice``): once this long passed since they were last at the
# checkout, so that whoever orders within minutes never gets it. The task runs
# hourly, so it leaves up to an hour later.
CHECKOUT_REMINDER_NOTICE_AFTER_MINUTES = int(
    getenv("CHECKOUT_REMINDER_NOTICE_AFTER_MINUTES", "30")
)
# The hourly runs between that email and the guest's first reminder, to read it
# and withdraw: 12, so an email of the evening is there the next morning before
# a reminder is. Less than CHECKOUT_REMINDER_CATCH_UP_HOURS, or a store
# whose only step is an early one could never remind a guest.
CHECKOUT_REMINDER_AFTER_NOTICE_HOURS = int(
    getenv("CHECKOUT_REMINDER_AFTER_NOTICE_HOURS", "12")
)
# How many of those emails one address gets in the time it rests between two
# sequences of reminders (``GUEST_SEQUENCE_REST``), unless it ordered since:
# nobody confirmed the address, and it can be typed into any number of carts.
CHECKOUT_REMINDER_NOTICES_PER_ADDRESS = int(
    getenv("CHECKOUT_REMINDER_NOTICES_PER_ADDRESS", "3")
)
# How many days that email counts for the same address, so that a guest who comes
# back and ticks the box again is not told again: its owner could withdraw, and
# still knows of it. A week is one purchase being decided; later the box is
# another occasion, and the email said that the address would be deleted by then.
CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS = int(
    getenv("CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS", "7")
)
# How long a guest order's uuid opens it (``Order.opens_for_guest``): long
# enough to pay, see the confirmation and follow a delivery. Store staff and a
# signed-in owner are not limited by it.
GUEST_ORDER_ACCESS_DAYS = int(getenv("GUEST_ORDER_ACCESS_DAYS", "14"))

# Levels of nesting: a section is level 1, its blocks level 2, theirs 3. A card
# in a tab in a layout is level 5, and a button in its footer level 7.
BUILDER_MAX_DEPTH = int(getenv("BUILDER_MAX_DEPTH", "8"))
BUILDER_MAX_DOCUMENT_BYTES = int(
    getenv("BUILDER_MAX_DOCUMENT_BYTES", str(256 * 1024))
)
BUILDER_MAX_PAGES = int(getenv("BUILDER_MAX_PAGES", "100"))

# The answers to the forms of a store's pages (``forms.answering``).
# How long a version of a page takes answers after it was replaced: a visitor
# may have it open while the store publishes again.
FORM_ANSWER_OLD_VERSION_HOURS = int(
    getenv("FORM_ANSWER_OLD_VERSION_HOURS", "24")
)
# What all visitors together may send to one form within an hour, and how
# many answers one store may keep.
FORM_ANSWERS_PER_FORM_PER_HOUR = int(
    getenv("FORM_ANSWERS_PER_FORM_PER_HOUR", "200")
)
FORM_ANSWERS_MAX_KEPT = int(getenv("FORM_ANSWERS_MAX_KEPT", "50000"))
# The same two for answers held as suspected spam: they never take the place
# of a real one.
FORM_ANSWERS_SPAM_PER_FORM_PER_HOUR = int(
    getenv("FORM_ANSWERS_SPAM_PER_FORM_PER_HOUR", "50")
)
FORM_ANSWERS_MAX_SPAM_KEPT = int(getenv("FORM_ANSWERS_MAX_SPAM_KEPT", "5000"))
# How full the store's place for answers is, in percent, when its team is told.
FORM_ANSWERS_NOTICE_AT_PERCENT = int(
    getenv("FORM_ANSWERS_NOTICE_AT_PERCENT", "80")
)
# How long suspected spam nobody handled is kept, whatever the store's period.
FORM_ANSWERS_SPAM_RETENTION_DAYS = int(
    getenv("FORM_ANSWERS_SPAM_RETENTION_DAYS", "30")
)
# How many emails about answers a store gets within an hour; the last one says
# that the next answers wait in the admin.
FORM_ANSWER_EMAILS_PER_HOUR = int(getenv("FORM_ANSWER_EMAILS_PER_HOUR", "20"))
# The size of one answer as it is kept, its labels included; a request may be
# twice that.
FORM_ANSWER_MAX_BYTES = int(getenv("FORM_ANSWER_MAX_BYTES", str(64 * 1024)))
# Named saves kept per document that no release points at; older ones go.
BUILDER_UNRELEASED_CHECKPOINTS_KEPT = int(
    getenv("BUILDER_UNRELEASED_CHECKPOINTS_KEPT", "20")
)
# The same for the versions an AI app made, counted apart so its many small
# edits never push a person's saves out.
BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT = int(
    getenv("BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT", "20")
)

# Most assets one ``builder/media/resolve`` call answers for.
BUILDER_MEDIA_RESOLVE_MAX_IDS = int(
    getenv("BUILDER_MEDIA_RESOLVE_MAX_IDS", "100")
)
# The staff ticket the store admin hands to the storefront editor, and the
# token the storefront trades it for (``builder.staff_session``). The ticket
# is single-use and rides a URL, so it lives a minute; the session is a
# working day and is never renewed by use.
BUILDER_STAFF_TICKET_TTL_SECONDS = int(
    getenv("BUILDER_STAFF_TICKET_TTL_SECONDS", "60")
)
BUILDER_STAFF_SESSION_TTL_SECONDS = int(
    getenv("BUILDER_STAFF_SESSION_TTL_SECONDS", str(8 * 60 * 60))
)
# Scheduled publishing: how far ahead a publish may be set, and how many may
# wait at once (``builder.scheduling``).
BUILDER_SCHEDULE_MAX_DAYS = int(getenv("BUILDER_SCHEDULE_MAX_DAYS", "365"))
BUILDER_MAX_PENDING_SCHEDULES = int(
    getenv("BUILDER_MAX_PENDING_SCHEDULES", "20")
)
# How long a resolved published page is kept. The key names the release,
# so a new release reads a new key and nothing is ever purged.
BUILDER_PUBLISHED_CACHE_SECONDS = int(
    getenv("BUILDER_PUBLISHED_CACHE_SECONDS", "86400")
)

# Minutes a provider refund attempt may stay PENDING before the provider is
# asked what became of it (``order.tasks.reconcile_pending_refunds``) and the
# store's dashboard lists it. Must stay under the 24 hours Stripe remembers an
# idempotency key for: until then a retry may reuse the attempt's key.
REFUND_RECONCILE_AFTER_MINUTES = int(
    getenv("REFUND_RECONCILE_AFTER_MINUTES", "60")
)
# Seconds after a staff or system order cancel before
# ``order.tasks.finish_pending_shipment_cancels`` takes it for one whose
# worker stopped before the courier was asked (#713). The courier is asked
# right after the cancel commits, so this only has to outlast that call with
# its retries; a run that overlaps it is harmless but asks twice.
ORDER_SHIPMENT_CANCEL_SWEEP_AFTER_SECONDS = int(
    getenv("ORDER_SHIPMENT_CANCEL_SWEEP_AFTER_SECONDS", "600")
)
# Hours after a staff or system order cancel during which a courier that
# gives no answer to the shipment cancel (unreachable, timed out, failing on
# its side) is asked again by that same sweep. Once they pass, the last
# failure is recorded as the courier's answer and staff take over. A refusal
# is an answer at once and is never asked again. 0 asks once.
ORDER_SHIPMENT_CANCEL_RETRY_HOURS = int(
    getenv("ORDER_SHIPMENT_CANCEL_RETRY_HOURS", "24")
)
PUSH_SUBSCRIPTION_RETENTION_DAYS = int(
    getenv("PUSH_SUBSCRIPTION_RETENTION_DAYS", "180")
)
if PUSH_SUBSCRIPTION_RETENTION_DAYS < 1:
    raise ImproperlyConfigured(
        "PUSH_SUBSCRIPTION_RETENTION_DAYS must be positive"
    )

# The longest run the validators of the two run settings accept
# (``loyalty.setting_validators``). A reading record is kept longer than that,
# or the sweep would delete one in the middle of a run.
LOYALTY_STREAK_MAX_DAYS = 31
LOYALTY_STREAK_MAX_GRACE_DAYS = 7
LOYALTY_STREAK_RETENTION_DAYS = int(
    getenv("LOYALTY_STREAK_RETENTION_DAYS", "90")
)
_longest_run = LOYALTY_STREAK_MAX_DAYS + LOYALTY_STREAK_MAX_GRACE_DAYS
if LOYALTY_STREAK_RETENTION_DAYS <= _longest_run:
    raise ImproperlyConfigured(
        f"LOYALTY_STREAK_RETENTION_DAYS must exceed {_longest_run} days."
    )

# Retention sweeps (``core.retention``): primary keys deleted per statement.
RETENTION_PURGE_BATCH_SIZE = int(getenv("RETENTION_PURGE_BATCH_SIZE", "1000"))
# Days a ``CachePurgeLog`` audit row (public schema, every store's purges)
# is kept.
CACHE_PURGE_LOG_RETENTION_DAYS = int(
    getenv("CACHE_PURGE_LOG_RETENTION_DAYS", "90")
)

# Days an uploaded file stays in storage after the last row that named it
# went (``core.unreferenced_files``). A restored database dump names the
# files of its own date, so this is longer than the oldest dump that can be
# restored: ``DATABASE_DUMP_RETENTION_DAYS`` plus the four weekly off-site
# copies of the dumps' volume. The store setting's description says 60.
UNREFERENCED_FILE_GRACE_DAYS = 60

# Tenant billing dunning (src/tenant/billing.py). WARN_DAYS before the
# term end the owner gets an expiry warning; GRACE_DAYS after it the
# store is suspended — but only once AUTO_SUSPEND is switched on
# (rollout default is notify-only: warnings and expired notices flow,
# nothing is suspended, and no email claims a suspension that did not
# happen). The platform admin's Plan & Billing page renders these live.
TENANT_BILLING = {
    "WARN_DAYS": int(getenv("TENANT_BILLING_WARN_DAYS", "14")),
    "GRACE_DAYS": int(getenv("TENANT_BILLING_GRACE_DAYS", "7")),
    "AUTO_SUSPEND": getenv("TENANT_BILLING_AUTO_SUSPEND", "False") == "True",
}

# Currency
DEFAULT_CURRENCY = getenv("DEFAULT_CURRENCY", "EUR")
CURRENCIES = ("EUR", "USD")
CURRENCY_CHOICES = [("EUR", "EUR €"), ("USD", "USD $")]

# Product favourites — per-user cap
MAX_FAVOURITES_PER_USER = int(getenv("MAX_FAVOURITES_PER_USER", "500"))

SEED_DEFAULT_COUNT = int(getenv("SEED_DEFAULT_COUNT", "10"))
SEED_BATCH_SIZE = int(getenv("SEED_BATCH_SIZE", "10"))

MEASUREMENT_BIDIMENSIONAL_SEPARATOR = "/"

# ---------------------------------------------------------------------------
# Tenant offboarding — retention of legally-mandated records
# ---------------------------------------------------------------------------
# When a tenant is destroyed, GDPR Art. 17/28(3)(g) requires its personal
# data to be erased — EXCEPT where Union or Member State law requires
# storage. Issued invoices are exactly that exception: the Greek Tax
# Procedure Code (Ν. 4987/2022, art. 13) requires accounting records to
# be kept for at least FIVE years from the END of the tax year in which
# the filing obligation arises. Because the return for tax year Y is
# filed in Y+1, five years from the end of that year lands on
# 31 December of Y+6 — hence the default below, expressed in years from
# the invoice's own tax year so the anchor is the legally correct one.
#
# Raise this where art. 36(2) extends the assessment period (unfiled
# returns, evasion indicators) — that can reach ten years. Lowering it
# below the statutory minimum would breach the retention duty; leaving
# records forever would breach storage limitation. Both directions are
# wrong, which is why this is an explicit, auditable knob rather than a
# constant buried in code.
TENANT_INVOICE_RETENTION_YEARS = int(
    getenv("TENANT_INVOICE_RETENTION_YEARS", "6")
)

# --------------------------------------------------------------------------
# Contact-attachment malware scanning (src/contact/scanners.py)
# --------------------------------------------------------------------------
# Which engine the CLUSTER runs, not what a store wants: a tenant cannot
# conjure a ClamAV deployment by ticking a box, so this is env, not an
# extra-setting. "null" records SKIPPED and relies on containment (a
# private tree with no URL, a staff-only streamed download, a magic-byte
# allow-list, and nothing on the server parsing the bytes) - which is the
# guarantee either way. "clamav" adds detection on top and needs a clamd
# reachable at CLAMAV_HOST; budget ~1.6 GB resident for its signatures
# and ~2.4 GB while it reloads them before enabling it.
# Per-tenant ceilings on attachment storage — see
# ``contact.attachments.storage_pressure``. The per-caller throttle is
# a REQUEST budget and bounds one visitor; these bound all of them at
# once, in BYTES, because the private tree is a shared volume that
# also holds invoice PDFs and filling it would take invoicing down as
# collateral.
#
# UNCLAIMED bounds abandoned uploads and is the alarm for a reaper
# that stopped: 512 MB fits a tenant's in-flight enquiries (20 x 25
# MB) comfortably.
#
# INTAKE bounds a FLOOD, over a rolling 24 hours and regardless of
# whether the uploads were claimed — claiming one exempts it from the
# reaper, so without this a caller who submits one enquiry per batch
# keeps every byte for the store's whole retention window. 1 GB/day is
# forty 25 MB tenders, which is a great deal more tenders than a
# quote-on-specification business receives in a day.
#
# Either at 0 disables that ceiling.
CONTACT_ATTACHMENTS_UNCLAIMED_BUDGET_MB = int(
    getenv("CONTACT_ATTACHMENTS_UNCLAIMED_BUDGET_MB", "512")
)
CONTACT_ATTACHMENTS_INTAKE_BUDGET_MB = int(
    getenv("CONTACT_ATTACHMENTS_INTAKE_BUDGET_MB", "1024")
)

CONTACT_ATTACHMENT_SCANNER = getenv("CONTACT_ATTACHMENT_SCANNER", "null")
CLAMAV_HOST = getenv("CLAMAV_HOST", "clamav")
CLAMAV_PORT = int(getenv("CLAMAV_PORT", "3310"))
CLAMAV_TIMEOUT = float(getenv("CLAMAV_TIMEOUT", "30"))

# Related Posts Strategies Configuration. In order of closeness: the posts
# of the same category on the same topic (the words they share), then the rest
# of the category, then posts sharing a tag.
RELATED_POSTS_STRATEGIES = [
    {
        "strategy": "blog.strategies.shared_terms_related_posts_strategy.SharedTermsRelatedPostsStrategy",
        "weight": 1.0,
    },
    {
        "strategy": "blog.strategies.default_related_posts_strategy.DefaultRelatedPostsStrategy",
        "weight": 0.6,
    },
    {
        "strategy": "blog.strategies.tag_based_related_posts_strategy.TagBasedRelatedPostsStrategy",
        "weight": 0.4,
    },
]
RELATED_POSTS_LIMIT = 8
# How many of the store's newest published posts, of every category, the
# shared-words strategy reads: a word's rarity is measured over them, and
# the candidates are those of the post's category
# (docs/blog-related-posts.md).
RELATED_POSTS_CANDIDATES = int(getenv("RELATED_POSTS_CANDIDATES", "500"))

# The most posts the RSS feed endpoint (``/blog/post/feed``) returns.
BLOG_FEED_LIMIT = 50

# ---------- Recommendations ----------
# Attach attribution windows (docs/recommendations-engine.md §5). An
# order line "attaches" to an impression of the same product when the
# impression was shown to the SAME CART within this many hours (one
# shopping journey, guest or signed in) or to the SAME SIGNED-IN
# CUSTOMER within this many days (saw it on the phone, bought on the
# laptop). Both matches are recorded, labelled by which window caught
# them, so the two definitions can be compared on data.
RECOMMENDATION_ATTACH_CART_WINDOW_HOURS = int(
    getenv("RECOMMENDATION_ATTACH_CART_WINDOW_HOURS", "24")
)
RECOMMENDATION_ATTACH_USER_WINDOW_DAYS = int(
    getenv("RECOMMENDATION_ATTACH_USER_WINDOW_DAYS", "7")
)
# ``attributes``: a feature (attribute value, tag, brand) carried by more
# active products than this is not used to find candidates — it bounds
# the work on a large catalogue and says little about similarity there.
RECOMMENDATION_ATTRIBUTES_MAX_FEATURE_PRODUCTS = int(
    getenv("RECOMMENDATION_ATTRIBUTES_MAX_FEATURE_PRODUCTS", "500")
)
# ``co_purchase``: orders from this many days back count; the strategy
# declines until the store has this many orders with two or more lines;
# a pair bought together in fewer orders than the support is noise.
RECOMMENDATION_CO_PURCHASE_WINDOW_DAYS = int(
    getenv("RECOMMENDATION_CO_PURCHASE_WINDOW_DAYS", "180")
)
RECOMMENDATION_CO_PURCHASE_MIN_ORDERS = int(
    getenv("RECOMMENDATION_CO_PURCHASE_MIN_ORDERS", "50")
)
RECOMMENDATION_CO_PURCHASE_MIN_SUPPORT = int(
    getenv("RECOMMENDATION_CO_PURCHASE_MIN_SUPPORT", "5")
)
# Nightly weight learning (``src/recommendation/learning.py``): the trailing
# window of events read, the impressions a strategy needs on a surface
# before its weight moves, and the lowest weight learning may set.
RECOMMENDATION_LEARNING_WINDOW_DAYS = int(
    getenv("RECOMMENDATION_LEARNING_WINDOW_DAYS", "30")
)
RECOMMENDATION_LEARNING_MIN_IMPRESSIONS = int(
    getenv("RECOMMENDATION_LEARNING_MIN_IMPRESSIONS", "200")
)
RECOMMENDATION_LEARNING_WEIGHT_FLOOR = float(
    getenv("RECOMMENDATION_LEARNING_WEIGHT_FLOOR", "0.05")
)
# Days a ``RecommendationEvent`` is kept. It must outlive the longest
# window a reader looks back over (learning, attribution), or the engine
# would learn from a truncated history.
RECOMMENDATION_EVENT_RETENTION_DAYS = int(
    getenv("RECOMMENDATION_EVENT_RETENTION_DAYS", "90")
)
_RECOMMENDATION_LONGEST_WINDOW_DAYS = max(
    RECOMMENDATION_LEARNING_WINDOW_DAYS,
    RECOMMENDATION_ATTACH_USER_WINDOW_DAYS,
    -(-RECOMMENDATION_ATTACH_CART_WINDOW_HOURS // 24),
)
if RECOMMENDATION_EVENT_RETENTION_DAYS < _RECOMMENDATION_LONGEST_WINDOW_DAYS:
    raise ImproperlyConfigured(
        "RECOMMENDATION_EVENT_RETENTION_DAYS "
        f"({RECOMMENDATION_EVENT_RETENTION_DAYS}) is shorter than the "
        "longest window the recommendation engine reads events over "
        f"({_RECOMMENDATION_LONGEST_WINDOW_DAYS} days)."
    )

# Days a ``PendingPaymentFee`` waits for the payment it is for. Viva retries an
# unanswered webhook hourly for 24 hours, so a fee whose payment is still not
# booked after this long belongs to a payment that never will be (abandoned,
# failed): the row is deleted.
PENDING_PAYMENT_FEE_RETENTION_DAYS = int(
    getenv("PENDING_PAYMENT_FEE_RETENTION_DAYS", "90")
)

# ---------- Store-admin tools over MCP (agent.staff) --------------------
# The host a store's staff connect an AI app on: the staff issuer of the
# public schema, served alone through ``agent.urls_connect``
# (``tenant.middleware.PlatformTenantMainMiddleware``) and outside the
# platform host's basic-auth. Empty turns the host off.
STAFF_CONNECT_HOST = getenv("STAFF_CONNECT_HOST", "")
# The most rows one list on ``/api/v1/agent/staff/*`` returns.
STAFF_AGENT_LIST_LIMIT = int(getenv("STAFF_AGENT_LIST_LIMIT", "50"))
# The most characters an action's input takes in a text whose column has no
# length of its own (a post's body).
STAFF_AGENT_TEXT_MAX_LENGTH = int(
    getenv("STAFF_AGENT_TEXT_MAX_LENGTH", "100000")
)
# The most proposals one staff member's AI app may have waiting in a store
# at once (``agent.actions.proposals.propose``, 409 ``too_many_proposals``).
STAFF_AGENT_WAITING_PROPOSALS_LIMIT = int(
    getenv("STAFF_AGENT_WAITING_PROPOSALS_LIMIT", "50")
)
# The days a sales or profit report covers when no start is given.
STAFF_AGENT_REPORT_DEFAULT_DAYS = int(
    getenv("STAFF_AGENT_REPORT_DEFAULT_DAYS", "30")
)

# ---------- Releases / What's New (releases/) ---------------------------
# Shared secret presented by the deployment-recorder job as
# ``X-Internal-Token`` on ``PUT /api/v1/internal/releases/sync``
# (``releases.sync``). Empty disables the endpoint (answers 404).
RELEASES_SYNC_SECRET = getenv("RELEASES_SYNC_SECRET", "")
