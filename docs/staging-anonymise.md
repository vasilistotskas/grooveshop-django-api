# Staging anonymisation

`manage.py staging_anonymise` replaces every customer identity in a database restored from production, so
staging keeps real orders, products, stock and amounts but no real person. Read this before you add a model,
a field that can hold personal data, or change the staging refresh.

It is step 4 of `grooveshop-infrastructure/scripts/staging-refresh.sh`; the operator side is in
`grooveshop-infrastructure/docs/staging.md`.

**The rule:** what is kept is named, with its reason, in `src/devtools/anonymise/exemptions.py`, and
everything else goes.

| File in `src/devtools/anonymise/` | What it does |
|---|---|
| `rules.py` | a decision for every model |
| `exemptions.py` | every reason something is kept |
| `engine.py` | the run |
| `scan.py` | the check that no original survived |
| `credentials.py` | clears production credentials, arms staging's |
| `redaction.py`, `fakes.py`, `pools.py` | finding and faking values |

## Adding a model or a field

A new model fails `test_every_model_is_scrubbed_deleted_or_declared_not_personal` until you decide:

| It holds | Add |
|---|---|
| a person's data | a `Scrub` in `REGISTRY` naming the fields and their `Kind`, and the `user_fk` or `order_fk` that says whose a row is, so it resolves the same fake person |
| personal behaviour or a credential of no use on staging | `Delete` |
| nothing about a person | `NOT_PERSONAL`, with the reason |

- A new e-mail, phone or IP field fails the field test the same way. One that really is not personal goes in
  `NOT_PERSONAL_FIELDS` with the reason. That also tells the scan its values may stand anywhere, so use it
  only for values that are not a customer's.
- Any other new text, JSON, list, file or UUID column on a scrubbed model needs a `Kind`
  (`REFERENCE` when it can carry an order, cart or gift-card id, `UUID` when whoever holds it can open the
  record, `URL` for a link to a document) or a line in `KEPT_COLUMNS` with the reason.
- **A new key inside a JSON column is seen by no test.** The key rules (`redaction.key_kind`) and value
  shapes catch most, but one holding what a customer typed, or their id, looks like any other. Name it in the
  model's `PERSONAL_METADATA`: erasure, the export and this command read it there.

## Where it runs

The refresh restores the dump into a scratch database, runs the command against it (`DB_NAME` overridden for
that one `kubectl exec`), and only then swaps it in under the name the staging services use. No staging pod,
worker or backup ever reads an un-scrubbed database. If the command fails, the refresh drops the scratch
database and stops.

- The command refuses to run unless `SYSTEM_ENV` is `staging`, and
  `devtools.anonymise.engine.anonymise_database` refuses again. Production's value is `production`.
- The run is one long transaction that computes between queries, so it lifts `statement_timeout` and
  `idle_in_transaction_session_timeout` for that transaction alone (`SET LOCAL`).

## What the run does

One transaction covers the public schema and every tenant schema (from the `Tenant` table; a schema with no
tenant row fails the run). It reads every schema first, remembering each original it will replace and each
value it will keep, then rewrites with `QuerySet.update` and `bulk_update`, never `save()`: the rewrite
sends no signal, so nothing is indexed or mailed and `updated_at` keeps its value. Deleted rows go through
`QuerySet.delete`, which does send signals: a deleted reading record or form answer still clears its cache.

Fakes are a pure function of a key: one account, its orders and its addresses become one fake person, a
second run changes nothing, and a tester's bookmark keeps meaning the same order. Names come from
hand-written Greek pools (Faker is not in the deployed image).

### Scrubbed in place

- Names, e-mails (`…@staging.invalid`), phones, usernames, addresses, company and VAT data, IP addresses, user
  agents, free text a customer typed, and the personal keys in carrier and audit JSON. Passwords become
  unusable, and avatars and birth dates are cleared.
- **Text and JSON columns** (`Kind.TEXT`, `Kind.JSON`) also lose every original the run replaces anywhere,
  such as another customer's name in a courier's answer or a cart's UUID in the stock log. They are read as the
  scan reads them (`scan.Canaries`), including an original the scan skips because it is also kept somewhere.
- ACS names the parties of a parcel `recipient`, `Parcel_Receiver` and `Parcel_Sender`; those keys are faked as
  names. An answer too long to store is kept as a `preview` of its text, which no key rule can read, so it is
  removed.
- **Phone numbers in free text and JSON** are found with libphonenumber (`core.utils.redaction.phone_spans`),
  with or without a country code, in any region of `PHONENUMBER_SERVED_REGIONS` (env, default `GR,CY`; an
  empty list or an unknown code stops the application at startup). A JSON number of 8 to 15 digits that is a
  phone becomes the fake string. About one in seven eight-digit references is also a valid Cypriot number and
  is replaced too.

### Removed

- From order and shipment metadata, every path GDPR erasure clears (`PERSONAL_METADATA` on `Order`,
  `AcsShipment`, `BoxNowShipment`): ad and analytics ids, a typed cancel reason, a note to the courier.
  Nothing about such a value says whose it is, so neither the key rules nor the scan could catch it.
- A typed cancel or withdrawal reason, also from the refund, ledger row, stock log and history that repeat it
  (`core.utils.redaction.redact`, six characters or longer).

### Deleted

Answers to the store's forms, sessions, Knox tokens, MFA and WebAuthn authenticators, social accounts and
tokens, e-mail confirmations, OIDC tokens, GDPR export rows, reading streaks and badge choices, search queries,
notifications and push subscriptions, stock reservations, admin log entries, the email log with its provider
events and suppression list (hashes under the production key), Conversions API logs, the agent gateway's order
events, Celery results, and every dj-stripe mirror row except the platform's own Stripe account (its API key
and webhook endpoint rows are wiped; `manage.py bootstrap_stripe` rebuilds them from a sandbox key).

### Links and credentials that work outside staging

- AADE's page of a document (`mydata_qr_url`, opened by the printed QR without a sign-in) and BoxNow's label
  become links that open nothing (`Kind.URL`).
- The gateway's checkout id and a contact upload's UUID become twins. An author's public profiles (`same_as`)
  are emptied.
- **Bearer values become twins**: every gift-card code and personal (user-assigned) promotion code becomes
  `STG-` plus a digest, and guest order, guest cart and gift-card purchase UUIDs (random version 4 in
  production) become version 5 UUIDs. A twin is a pure function of its original, so `cart_uuid` in order
  metadata and recommendation events still matches its cart. A column that carries one inside a reference
  (`offline_<order uuid>` in `Order.payment_id`, ACS payout references) is a `Kind.REFERENCE`: only the UUID
  changes. Public promotion codes are marketing and stay. The scan searches for the originals too.

### Production credentials are cleared

Staging's field-encryption keys open production's ciphertext, so a restored `Tenant` row would give anyone with
staging admin, a shell or a dump the live Stripe, Viva, ACS, BoxNow, myDATA, chat and ACP secrets.

- `credentials.py` derives the columns from the model: every `EncryptedCharField`, every text field with an
  integration prefix (merchant ids, public keys, analytics ids) and every `*_live_mode` boolean (forced off).
- One `UPDATE` clears them without decrypting, so a token no key opens is cleared, not an error. The dj-stripe
  key rows are wiped and OAuth app secrets blanked.
- The run then checks every `EncryptedCharField` column of every model and fails if one holds a value.
- A store's [web push](web-push.md) key pair is cleared and its devices deleted.

Staging's own sandbox credentials come from its sealed secrets, written by
`grooveshop-infrastructure/scripts/staging-arm-features.py` through `credentials.arm_credentials`. It reads the
`STAGING_TENANT_CREDENTIALS` JSON (`{schema: {field: value}}`) and:

- accepts only the credential columns this module derives;
- refuses unless `SYSTEM_ENV` is `staging`;
- refuses a tenant with a live-mode switch on, or whose primary domain is not a staging host: one label
  (`staging`, `<name>-staging`, `staging-<name>`, matched whole) under a parent in `STAGING_DOMAIN_SUFFIXES`;
- takes a store's web push pair only as both keys (`vapid_private_key`, `vapid_public_key`, from one call of
  `tenant.validators.generate_vapid_keys`). A store without one gets a pair with its next save.

### Switched off

The settings in `rules.FORCED_OFF_SETTINGS` (`INDEXNOW_ENABLED`), in every schema. Settings are restored from
production, so a switch that calls the public internet would arrive on: staging would announce its own URLs
to IndexNow. The row stays with its value off (written through `_base_manager`, since `Setting.get` reads a
cache keyed by schema).

## What is kept

Orders, items, payments, invoice amounts, products, stock, prices, promotions, gift-card balances, loyalty
points and translations, plus:

- **Platform staff.** In the public schema, accounts with `is_staff`, `is_superuser` or a tenant membership keep
  their passwords and sign-in addresses. Any other public account is scrubbed, and so are an operator's other
  rows, such as a saved address. A cache purge by an account that is no longer an operator's gets a fake
  address.
- **Shared demo logins.** A store with `DEMO_ACCOUNT_ENABLED` keeps the accounts named by `DEMO_ACCOUNT_EMAIL`
  and `DEMO_ACCOUNT_B2B_EMAIL` able to sign in: address and password stay (`Scrub.kept_for_demo`). The password
  is on the login page, so an order, address or profile of such a login can be a real visitor's, and all of
  that is scrubbed.

## How coverage is guaranteed

1. **`rules.py`** resolves every model to a `Scrub`, a `Delete` or a `NOT_PERSONAL` reason.
2. **Guard tests** (`tests/unit/devtools/test_anonymise_covers_every_model.py`) fail CI when a model has no
   decision; a field that looks personal is neither scrubbed nor in `NOT_PERSONAL_FIELDS`; another text, JSON,
   list, file or UUID column of a scrubbed model is neither scrubbed nor in `KEPT_COLUMNS` (the tenant row
   aside); a JSON path erasure clears is not removed here; a setting naming the store is missing from
   `STORE_IDENTITY_SETTINGS`; or erasure (`user.services.gdpr.anonymise_and_delete_user`) handles a model called
   not personal. It reuses the erasure test's detector.
3. **The residual scan** (`scan.py`) runs at the end of every refresh. It collects every original e-mail,
   phone, IP and full name replaced, then reads every text, JSON, list, UUID and inet column of every table in
   every schema, including tables no rule mentions. A survivor rolls the run back, reported as
   `schema.table.column` and a count, never the value. It does not search for addresses or VAT numbers (too
   common to fail a refresh over); the rules still replace them. Phones match in every national form.

The scan is the guarantee; the rules and guard tests keep it from failing in practice.

**A value kept on purpose is no leak.** A store owner can also be its customer with the store's mailbox, and an
operator can shop with their own phone. The customer row is faked, the same value stays on the tenant row,
settings, pages and legal texts, so the scan does not search for it: what `NOT_PERSONAL_FIELDS` columns,
`STORE_IDENTITY_SETTINGS` and kept accounts hold (an operator's bio aside, which can name anyone), and values
that equal one of the run's fakes. Rules still replace such a value in every column they cover.

## Nightly dumps are off on staging

Staging is a refreshable clone, so its own `pg_dump` protects nothing. `DATABASE_BACKUPS_ENABLED=False` (default
`True`, production's behaviour) removes `scheduled-database-backup` and `cleanup-old-backups` from
`CELERY_BEAT_SCHEDULE`.

- The restored database carries production's rows for them; beat deletes every undeclared row when it starts
  (`src/scheduler/beat.py`). A refresh that swaps the database while beat runs leaves them until the next beat
  restart.
- Nothing else reads the dump directory, so no alert depends on it.

## Not covered

- **Files.** Avatars are cleared in the database, and the refresh leaves `uploads/users` out of the media copy.
  Contact attachments, invoice PDFs and GDPR export bundles are in the private media root, which is not copied.
- **Platform staff tokens** are copied as they are: they are digests, and staging keeps operator logins.
- **Store contact details.** A published contact and sender mailbox stay (`NOT_PERSONAL_FIELDS`); the owner
  e-mail and carrier notification phone are replaced.
- **Manufacturers and responsible persons** (`product.Manufacturer`) stay, being business contacts shown on
  product pages, those no product uses yet included. Replacing only unused ones would fail the refresh: two
  rows may name one manufacturer with one e-mail, and the scan would find it in the row in use.

## Tests

| Test | What it covers |
|---|---|
| `tests/unit/devtools/test_anonymise_covers_every_model.py` | the guards |
| `tests/unit/devtools/test_anonymise_values.py` | fakes, redaction, scanner |
| `tests/unit/devtools/test_anonymise_credentials.py` | an encrypted field with no clear, a secret-looking plain field left behind |
| `tests/unit/devtools/test_anonymise_agent_changes.py` | the AI apps' change records |
| `tests_mt/test_staging_anonymise.py` | two seeded stores plus public: no original survives, staff and demo logins kept, amounts and links real, an unruled leak rolls back, production and orphan schemas refused, second run changes nothing |
| `tests_mt/test_staging_anonymise_shared_values.py` | one value in several places |
| `tests_mt/test_staging_anonymise_kept_values.py` | what is kept hides nothing: demo logins, typed reasons, cut answers, names in logs, link ids |

```bash
DB_NAME=gs_staging_scrub uv run pytest tests/unit/devtools -n0
DB_NAME=gs_staging_scrub uv run pytest tests_mt/test_staging_anonymise*.py -n0
```
