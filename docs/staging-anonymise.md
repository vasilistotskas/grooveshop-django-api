# Staging anonymisation

`manage.py staging_anonymise` replaces every customer identity in a database
restored from production, so staging keeps real orders, products, stock and
amounts but no real person. It is step 4 of
`grooveshop-infrastructure/scripts/staging-refresh.sh` (`grooveshop-infrastructure/docs/staging.md`
has the operator side).

Staging keeps more than identities alone (orders, products, stock, amounts), and
**every** customer identity is replaced. The rule: what is kept is named, with
its reason, in `src/devtools/anonymise/exemptions.py`, and everything else goes. Two kinds
of account keep signing in: in `public`, the operators (staff, superusers and
store members), and in a store schema, the shared demo logins, of which only
the address and the password stay.

## Where it runs

The refresh restores the dump into a scratch database, runs this command
against it (`DB_NAME` overridden for that one `kubectl exec`), and only then
swaps the scratch database in under the name the staging services use. No
staging pod, worker or backup ever reads an un-scrubbed database. If the command
fails, the refresh drops the scratch database and stops.

The command refuses to run unless `SYSTEM_ENV` is `staging`, and
`devtools.anonymise.engine.anonymise_database` refuses again, so no caller can
skip the check. Production's value is `production`.

The run is one long transaction that computes between its queries, so it lifts
the session's `statement_timeout` and `idle_in_transaction_session_timeout`
(`src/settings/database.py`) for that transaction alone (`SET LOCAL`).

## No nightly dump on staging

Staging is a refreshable clone, so its own `pg_dump` has nothing to protect.
`DATABASE_BACKUPS_ENABLED=False` (default `True`, which is production's
behaviour) removes both `scheduled-database-backup` and `cleanup-old-backups`
from `CELERY_BEAT_SCHEDULE`. The restored production database carries those
rows, and beat deletes every row the schedule does not declare when it starts
(`src/scheduler/beat.py`).
A refresh that swaps in a database while beat keeps running leaves the rows
until the next beat restart. Nothing else reads the dump directory: the health
monitor checks the database, Redis and Celery, never the existence or age of a
backup, so no alert depends on it.

## What it does

The whole run is one transaction over the public schema and every tenant
schema (discovered from the `Tenant` table; a schema with no tenant row fails
the run). It first reads every schema, before any row changes, and remembers
every original it will replace and every value it will keep; then it rewrites. It uses `QuerySet.update`, `bulk_update` and `delete` only, never
`save()`, so no signal fires: nothing is indexed, mailed, queued or
cache-invalidated by the rewrite, and `updated_at` keeps its value.

- **Scrubbed in place**, with deterministic fakes: names, e-mail addresses
  (`...@staging.invalid`), phones, usernames, addresses, company and VAT data,
  IP addresses, user agents, free text a customer typed, and the personal keys
  inside carrier and audit JSON. Passwords become unusable. Avatars and birth
  dates are cleared.
- **Text and JSON columns** (`Kind.TEXT`, `Kind.JSON`) also lose every original
  the run replaces anywhere, not only their own row's: another customer's name
  in a courier's answer, a cart's UUID in the stock log. They are searched with
  the scan's own reading (`scan.Canaries`), so the scan cannot find one there,
  and for every original, one the scan leaves out because it is also kept
  somewhere (below) included.
  ACS names the parties of a parcel without the word "name" (`recipient`,
  `Parcel_Receiver`, `Parcel_Sender`); those keys are faked as names. An answer
  too long to store is kept as the start of its text, which no key rule can
  read: that text (`preview`) is removed.
- **Removed from order and shipment metadata**, not faked: every path GDPR
  erasure clears (`PERSONAL_METADATA` on `Order`, `AcsShipment` and
  `BoxNowShipment`). Among them are the ids an ad or analytics platform knows a
  visitor by, the reason a customer typed for a cancel, their note to the
  courier. Nothing about such a value says whose it is, so neither the rewrite
  by key nor the residual scan could catch one.
- **A typed cancel or withdrawal reason** is also cut from the records of its
  order that repeat it (refund, ledger row, stock log, history), found as erasure
  finds it (`core.utils.redaction.redact`): six characters or longer.
- **Links and ids that open a record outside staging**: AADE's page of a
  document (`mydata_qr_url`, which the printed QR opens without a sign-in) and
  BoxNow's label become links that open nothing (`Kind.URL`). The gateway's
  checkout id and a contact upload's UUID become twins. An author's public
  profiles (`same_as`) are emptied.
- **Phone numbers in free text and JSON** are found by libphonenumber
  (`core.utils.redaction.phone_spans`), written with or without a country
  code, in any region listed in `PHONENUMBER_SERVED_REGIONS` (env, comma
  separated, default `GR,CY`; an empty list or a code libphonenumber does not
  know stops the application at startup: a Cypriot `99123456` is a number as much as a
  Greek `6941234567`). A JSON number of 8 to 15 digits is read as its digits
  and, when it is a phone, replaced by the fake string, as under a phone key.
  About one in seven eight-digit references is also a valid Cypriot number and
  is replaced too: the price of finding a number written without `+357`.
- **Bearer credentials that work on production** are replaced by a staging
  twin that cannot equal a production value: every gift-card code and every
  personal (user-assigned) promotion code becomes `STG-` plus a digest, and
  the guest order, guest cart and gift-card purchase UUIDs become version 5
  UUIDs (production's are random version 4). A twin is a pure function of its
  original, so `cart_uuid` in order metadata and recommendation events still
  matches its cart, and a second run changes nothing. A column that can carry
  one inside a reference (`offline_<order uuid>` in `Order.payment_id`, the
  references ACS echoes on a payout) is a `Kind.REFERENCE`: the UUID becomes its
  twin and the rest stays. Public promotion codes are marketing and stay. The
  residual scan also searches for the originals, a UUID inside a longer token
  included.
- **Production credentials are cleared**, not scrubbed: staging's
  field-encryption keys open production's ciphertext, so a restored `Tenant`
  row would hand anyone with staging admin, a shell or a dump the live Stripe,
  Viva, ACS, BoxNow, myDATA, chat and ACP secrets. `src/devtools/anonymise/credentials.py`
  derives the columns from the model: every `EncryptedCharField` whatever its
  name, every text field that starts with an integration prefix (merchant ids,
  public keys, analytics ids) and every `*_live_mode` boolean (forced off). It
  is one `UPDATE` that never decrypts, so a token no key opens is cleared
  rather than raising. The dj-stripe API key and webhook endpoint rows are
  wiped and the OAuth app secrets blanked. After clearing, the run checks every
  `EncryptedCharField` column of every model itself and fails if any holds a
  value. Staging's own sandbox credentials come from its sealed secrets,
  written by `grooveshop-infrastructure/scripts/staging-arm-features.py`, through
  `credentials.arm_credentials`: it reads the `STAGING_TENANT_CREDENTIALS` JSON
  (`{schema: {field: value}}`), accepts only the credential columns this module
  derives, and refuses to run unless `SYSTEM_ENV` is `staging`, and refuses a tenant that has a
  live-mode switch on or whose primary domain is not a staging host
  (`is_staging_host`): exactly one label, then a parent in
  `STAGING_DOMAIN_SUFFIXES`. The label is `staging` with optional hyphenated
  parts around it (`staging`, `<name>-staging`, `staging-<name>`), matched whole, never as a
  substring. A store's [web push](web-push.md) key pair is cleared with them,
  and its devices are deleted. A store whose pair is in that document
  (`vapid_private_key` and `vapid_public_key`, from one call of
  `tenant.validators.generate_vapid_keys`; one without the other is refused)
  gets that one; any other gets a
  pair of its own with its next save.
- **Deleted**: the answers to the forms of a store's pages (a store asks what
  it likes, so no rule can tell a name from a colour), sessions, Knox tokens, MFA and WebAuthn authenticators, social
  accounts and tokens, e-mail confirmations, OIDC tokens, GDPR export rows, reading streaks and badge preferences,
  search queries, notifications and push subscriptions, stock reservations, admin log entries, the email log, its provider
  events and the suppression list (hashes under the production key),
  Conversions API logs, the agent gateway's order events (production's to
  send, not staging's), Celery results, and every dj-stripe mirror row except
  the platform's own Stripe account (the API key and webhook endpoint rows are
  wiped, and `manage.py bootstrap_stripe` rebuilds them from a sandbox key).
- **Switched off**: the settings in `rules.FORCED_OFF_SETTINGS` (today
  `INDEXNOW_ENABLED`), in every schema. Store settings are restored from
  production as they are, so a switch that makes the application call out
  to the public internet would arrive on: staging would announce its own
  URLs to the public IndexNow endpoint. The row is kept and its value set
  to off through `_base_manager` (`Setting.get` reads a cache keyed by
  schema); a second run finds nothing to change.
- **Kept real**: orders, items, payments, invoices' amounts, products, stock,
  prices, promotions, gift-card balances, loyalty points, translations.

Fakes are a pure function of a key, so the same account, its orders and its
addresses resolve to one fake person, a second run changes nothing, and a
tester's bookmark of an order keeps meaning the same order. Names come from
hand-authored Greek pools in `src/devtools/anonymise/pools.py` (Faker is a dev-only
dependency and is absent from the deployed image).

### What keeps working

- **Platform staff.** In the public schema, `user_useraccount` is the platform
  table: accounts with `is_staff`, `is_superuser` or a tenant membership are
  left untouched, passwords included, with their sign-in addresses. Any other
  public account is residue and is scrubbed, and so are an operator's other
  rows (a saved address). The cache purge log keeps an operator's address on the same
  terms: a purge by an account that is no longer an operator's gets a fake one.
- **The shared demo logins.** A store with `DEMO_ACCOUNT_ENABLED` keeps the two
  accounts named by `DEMO_ACCOUNT_EMAIL` and `DEMO_ACCOUNT_B2B_EMAIL` able to
  sign in: their address and password stay (`Scrub.kept_for_demo`). The password
  is on the login page, so an order, a saved address or a profile of such a
  login can be a real visitor's, and all of it is scrubbed like anyone's.

## How coverage is guaranteed

Three layers, each failing differently.

1. **`src/devtools/anonymise/rules.py`** resolves every model to a `Scrub`, a
   `Delete`, or a `NOT_PERSONAL` entry with a reason
   (`exemptions.py`, which holds every reason something is kept).
2. **Guard tests** (`tests/unit/devtools/test_anonymise_covers_every_model.py`)
   fail CI when a model has no decision, when a field that looks personal (an
   e-mail, phone or IP field, or a name-shaped column) is neither scrubbed nor
   named in `NOT_PERSONAL_FIELDS`, when any other text, JSON, list, file or UUID
   column of a scrubbed model is neither scrubbed nor named in `KEPT_COLUMNS`
   (the tenant row aside), when a path erasure clears inside a JSON column is
   not removed here, when a setting that names the store is missing from
   `STORE_IDENTITY_SETTINGS`, and when GDPR erasure
   (`user.services.gdpr.anonymise_and_delete_user`) handles a model this table
   calls not personal. It reuses the erasure test's own detector, so the two
   cannot drift.
3. **The residual scan** (`src/devtools/anonymise/scan.py`) runs at the end of every
   refresh. It collects every original e-mail, phone, IP and full name the run
   replaced (a phone as its national numbers in each served region, so `+357 99
   123456`, `99123456` and `35799123456` are one number), then reads every text, JSON, list, UUID and inet column of every table in
   every schema, including tables no rule mentions, and fails the run (rolling
   it back) if one survived. It reports `schema.table.column` and a count,
   never the value. It cannot search for addresses or VAT numbers (too common a
   string to fail a refresh over); the rules still replace them.

**What staging keeps on purpose is no leak.** A store's owner can be its
customer with the store's own mailbox, and an operator can shop at a store with
their own phone. The customer's row is faked, and the same value stays on the
tenant row, in the settings, on the pages and in the legal texts. So the scan
does not search for a value that is kept: what the columns in
`NOT_PERSONAL_FIELDS` hold, what the settings in `STORE_IDENTITY_SETTINGS` hold
(the legal name, published mailboxes and phones, the demo logins), and what kept
accounts keep, but for an operator's bio, which can name anyone. Nor for a value
that is also one of the run's fakes: they are common Greek names. This is about
the scan alone, for columns no rule covers: wherever a rule covers the column,
such a value is replaced like any other. Any other original in a page or a
setting still fails the run.

**No test sees a new key inside a JSON column.** The key rules
(`redaction.key_kind`) and the value shapes catch most, but a key that holds what
a customer typed, or an id of theirs, looks like any other. Name it in the
model's `PERSONAL_METADATA`: erasure, the export and this command read it there.

The scan is the guarantee; the rules and guard tests are what keep it from
failing in practice.

## Adding a model or a field

A new model fails `test_every_model_is_scrubbed_deleted_or_declared_not_personal`
until you decide:

- it holds a person's data: add a `Scrub` to `REGISTRY` naming the fields and
  their `Kind`, and the foreign key (`user_fk` / `order_fk`) that says whose
  data a row is, so it resolves the same fake person as the order or account;
- it is personal behaviour or a credential with no value on staging: `Delete`;
- it holds nothing about a person: add it to `NOT_PERSONAL` with the reason.

A new e-mail, phone or IP field fails the field test the same way. A field
that really is not personal goes in `NOT_PERSONAL_FIELDS` with the reason.
Naming a field there also tells the scan that its values may stand anywhere, so
it is only for values that are not a customer's.

Any other new text, JSON, list, file or UUID column on a scrubbed model needs a
`Kind` (`REFERENCE` when it can carry an order, cart or gift-card id, `UUID` when
whoever holds it can open the record, `URL` for a link to a document) or a line
in `KEPT_COLUMNS` with the reason.

## Tests

- `tests/unit/devtools/test_anonymise_covers_every_model.py` — the guards.
- `tests/unit/devtools/test_anonymise_values.py` — fakes, redaction, scanner.
- `tests/unit/devtools/test_anonymise_credentials.py` — an encrypted field on any
  model without a clear, a secret-looking plain field left behind.
- `tests_mt/test_staging_anonymise.py` — two seeded tenant schemas plus the
  public schema: no original value survives in any table (read back
  independently of the command's own scanner), staff and demo logins kept,
  amounts and links real, an unruled leak fails and rolls back, production is
  refused, an orphan schema is refused, a second run changes nothing.
- `tests_mt/test_staging_anonymise_shared_values.py` — one value in several
  places: an owner or an operator who is also a customer, a bearer UUID copied
  into other tables, names under the carrier's own keys, a customer named like
  a fake.
- `tests_mt/test_staging_anonymise_kept_values.py` — what is kept hides nothing:
  orders and a profile behind a shared demo login, a typed cancel reason and its
  copies, an answer cut short, a store owner's or an operator's name in a log,
  a UUID without dashes, links that open a document.

```bash
DB_NAME=gs_staging_scrub uv run pytest tests/unit/devtools -n0
DB_NAME=gs_staging_scrub uv run pytest tests_mt/test_staging_anonymise*.py -n0
```

## Not covered

- **Files.** Avatars are cleared in the database; the refresh script also keeps
  `uploads/users` out of the media copy. Contact attachments, invoice PDFs and
  GDPR export bundles live under the private media root, which the refresh
  does not copy.
- **Platform staff tokens** are copied as they are: they are stored as digests
  and staging keeps operator logins.
- **Store contact details.** A store's published contact and sender mailboxes
  stay (`NOT_PERSONAL_FIELDS`); its owner e-mail and carrier notification phone
  are replaced.
- **Manufacturers and their responsible persons** (`product.Manufacturer`).
  Business contacts recorded to be shown on the product pages stay too, those no
  product uses yet included. Replacing only the unused ones would fail the
  refresh: two rows may name one manufacturer with one e-mail (each with its own
  responsible person), and the residual scan would find it in the one in use.
