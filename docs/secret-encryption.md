# Encryption of secrets at rest

A store's third-party credentials live on its `tenant.Tenant` row, in the
public schema. They are stored as Fernet tokens (`cryptography`:
AES-128-CBC with an HMAC-SHA256 tag), so a database dump, replica or backup
that leaves the cluster carries ciphertext only. The application reads and
writes plain strings: `EncryptedCharField` (`src/core/db/encrypted_fields.py`)
encrypts on write and decrypts when a row is loaded.

The secrets of authenticator apps and recovery codes, staff's and customers',
are encrypted with the same keys in allauth's own table: "Authenticator
secrets" below.

## What is encrypted

Every `EncryptedCharField` on `Tenant`: `stripe_secret_key`,
`cloudflare_api_token`, `meta_capi_access_token`, `viva_wallet_api_key`,
`viva_wallet_client_secret`, `viva_wallet_webhook_verification_key`,
`acs_api_key`, `acs_company_password`, `acs_user_password`,
`box_now_client_secret`, `box_now_webhook_secret`, `acp_bearer_token`,
`ai_api_key`, `mydata_subscription_key`,
`resend_api_key`, `resend_webhook_secret`. Each maps onto a
`<name>_encrypted` text column (the newest — `ai_api_key`,
`mydata_subscription_key`, and the two `resend_*` fields — keep their
own column name). `mydata_user_id` is the TAXISnet username, an
identifier like `acs_user_id` and `viva_wallet_client_id`, and stays
plaintext.

The fields are excluded from `HistoricalTenant`, so no snapshot table holds
them either.

## The key

`FIELD_ENCRYPTION_KEYS` is a comma-separated list of Fernet keys, read in
`src/settings/env.py`. The first key encrypts; every key decrypts. It is never
derived from `SECRET_KEY`, so rotating one does not touch the other.

- Production and staging refuse to start without it, and refuse an entry
  that is not a valid Fernet key. Dev and CI fall back to a fixed,
  insecure key so a checkout boots; data written under it is not protected.
- `tests/settings.py` pins a fixed key.
- Generate a key with
  `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- **Losing every key loses every secret.** Keep the key in the
  `backend-secrets` SealedSecret and in the operator's own secret store;
  a database backup is useless without it. Merchants can re-enter their
  credentials, but only after the operator tells them to. Nobody with an
  authenticator app can sign in with it until it is removed: "When no key
  opens one" below.
- The key must be present in every namespace and for the PreSync hook that
  runs the migrations.

## Behaviour to know

- The empty string stays empty and is never encrypted, so `if
  tenant.stripe_secret_key` and `exclude(field="")` still work.
- Fernet is randomised: one plaintext gives a different token each time.
  A lookup, index or `unique` constraint on a non-empty value can never
  match. Filter on a plain column and compare in Python (the edge purge in
  `src/core/cache/edge.py` does).
- A token no configured key opens raises `DecryptionError` when the row is
  loaded. That is deliberate: a store never silently runs with a
  ciphertext as its credential. If the key was lost or replaced, the
  tenant row cannot be loaded until the right key is back.
- Every save of a `Tenant` re-encrypts all its secrets (a different token,
  the same plaintext). Measured on the dev machine: decrypting one token
  takes about 5 microseconds, a fully populated row about 70 microseconds.
- `dumpdata` and the admin export the decrypted value of a `Tenant` field,
  like any read through the model. An authenticator's they give as it is
  stored, encrypted.
- A store role never sees a secret the platform sets. On the store's own
  profile, the encrypted fields that are not in
  `TENANT_SELF_EDITABLE_FIELDS` (`acp_bearer_token`,
  `cloudflare_api_token`, `resend_api_key`, `resend_webhook_secret`) are replaced by a read-only "set / not set"
  column (`<name>_is_set`), because Django renders a read-only field as
  text, decrypted. The platform operator still edits the real field. A
  secret the merchant owns and may edit (Stripe, Viva, ACS, BoxNow,
  myDATA, Meta) is still shown in its form to that store's Admin and
  Owner. `ai_api_key` is the merchant's too, but write-only: its input
  never shows the saved key (a blank input keeps it), a view-only page
  shows `ai_api_key_is_set` instead, and `TenantAdminSerializer` accepts
  it without returning it (`ai_api_key_set` says whether one is saved).

## Rotating the key

1. Generate a new key and put it **first** in `FIELD_ENCRYPTION_KEYS`,
   keeping the old one: `FIELD_ENCRYPTION_KEYS=<new>,<old>`. Update the
   `backend-secrets` SealedSecret in every namespace.
2. Deploy, so every backend and Celery pod runs with both keys. New writes
   use `<new>`; old tokens still decrypt.
3. Once the rollout has finished, from a `grooveshop-infrastructure` checkout, run
   `uv run -q scripts/manage-pod.py production rotate_tenant_secrets` (and the
   same with `staging` for its key), twice. It runs in a pod of its own, with the
   Deployment's keys (`grooveshop-infrastructure/docs/deploying.md`, "Running
   `manage.py`"). It re-encrypts every token an older key wrote, on the
   `Tenant` rows and on the authenticator rows of `public` and of every
   store's schema, suspended stores included, and prints only counts:

   ```text
   Re-encrypted N value(s) across M tenant(s); K already under the primary key.
   Authenticators in S schema(s): re-encrypted N, encrypted M that were not yet; K already under the primary key.
   ```

   It is idempotent, and the second run must report nothing re-encrypted and
   nothing encrypted: a page that was saving a row while the first run passed
   can have put the older token back. A token no configured key opens aborts
   the run, naming the tenant and the field, or the schema and the
   authenticator's id, never a value. All of them are read before anything is
   written, so an aborted run has changed nothing. Put the missing key back,
   or remove that authenticator ("When no key opens one" below), and run it
   again.
4. Remove `<old>` from `FIELD_ENCRYPTION_KEYS` and deploy again. Never
   before step 3 has finished: whatever only `<old>` opens is lost with it.

Do not skip step 2: a pod that still has only `<old>` cannot read a token
written under `<new>`.

## Authenticator secrets

allauth keeps the second factor in `mfa_authenticator.data`: the staff's rows
in `public`, each store's customers' in the store's schema. Three values there
are secrets, stored as Fernet tokens: the `secret` of an authenticator app, the
`seed` its recovery codes are made from, and each of `migrated_codes`, a list
in place of the seed where codes came from another system. The rest of the JSON
(which codes are spent, when they were shown) is plain, and so is a passkey's
row, which holds a public key.

- `core.adapter.MFAAdapter` (`MFA_ADAPTER`) encrypts and decrypts. allauth
  calls it for every row it makes and every one it reads, so code that writes
  an authenticator goes through allauth's classes (`TOTP.activate`,
  `RecoveryCodes.activate`), tests included, and never fills `data` by hand.
- **Decrypted only when needed.** Loading a row does not decrypt it. Checking
  a code does, and so does showing or counting recovery codes, for that row
  alone.
- `src/core/authenticator_secrets.py` is the one place that knows which values
  are secrets. What rewrites stored rows (a migration,
  `rotate_tenant_secrets`) goes through its `rewrite`: one row at a time, read
  under its lock, the secrets changed and nothing else. A copy read before the
  lock would make a recovery code spent meanwhile good again.
- A tenant export (`dumpdata`) carries these rows encrypted, so they work
  nowhere else: a store that moves away has its customers set up their second
  factor again. The staging refresh deletes them
  ([`staging-anonymise.md`](staging-anonymise.md)), and a customer's own data
  export does not include them.
- allauth's "trust this browser" (`MFA_TRUST_ENABLED`, off) recognises a
  browser by the stored seed. Were it switched on, every rotation would make
  those browsers ask for a code again.

### When no key opens one

No code can be checked, so no code is accepted: the sign-in is refused, never
let through on the password alone. One ERROR line of `core.adapter` names the
schema and the row's id at each try.

- **Staff**, at the admin login: "Sign-in is temporarily unavailable, try
  again shortly." The token endpoint answers `503 staff_login_unavailable`.
  The try counts towards the lockout like any other, because the account's
  other row may still be readable, and guessing at it stays bounded.
- **Customers**, at `/_allauth/`, and staff on their own "Two-step
  verification" page: 503 `temporarily_unavailable`, the answer of every
  security check that cannot run ([`error-contract.md`](error-contract.md)).
  A customer who also has a passkey signs in with that.

Put the key back if it exists anywhere: nothing else is needed. If it is lost:

- **a staff member**: `manage.py reset_staff_mfa <email>`
  ([`api-staff-identity.md`](api-staff-identity.md)); the next login sets up
  a new app.
- **a customer**: there is no command. A platform superuser opens the store's
  admin, System, "MFA Authenticators", and deletes the customer's rows, the
  app and the recovery codes both (recovery codes left behind would be kept,
  unreadable, by the next app). The customer then signs in with the password
  alone and sets up a new app. Be sure first that it is the customer who asks.

### Where this stands

The rows became encrypted in three releases, because each release has to read
what the one after it writes, for its rollout and for a rollback:

1. (Shipped.) `decrypt` reads both forms.
2. (This release.) `encrypt` writes the encrypted form, `user` migration
   `0048` converts the rows of every schema, and `rotate_tenant_secrets`
   covers them. A rollback may go to release 1, not to one before it. The pods
   of release 1 go on writing their form until the rollout ends, so run
   `rotate_tenant_secrets` once after it: "encrypted M that were not yet"
   counts what it found.
3. (Next.) A migration converts whatever is left, and `decrypt` stops reading
   the other form.

## Not covered

Secrets stored elsewhere are outside this field: dj-stripe's `APIKey` and
`WebhookEndpoint` rows, allauth's `SocialApp`/`SocialToken`, and whatever a
tenant export (`dumpdata`) writes to disk.
