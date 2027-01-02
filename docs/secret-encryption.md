# Encryption of secrets at rest

Which secrets are stored encrypted, which key opens them, and how to rotate or recover it. Read it before
you add a credential field, rotate `FIELD_ENCRYPTION_KEYS`, roll a release back, or answer a
`DecryptionError`.

Secrets are Fernet tokens (`cryptography`: AES-128-CBC with HMAC-SHA256). A database dump, replica or
backup that leaves the cluster carries ciphertext only.

## What is encrypted

Two places use the same keys.

- **A store's third-party credentials** on its `tenant.Tenant` row, in the `public` schema. Every field
  is an `EncryptedCharField` (`src/core/db/encrypted_fields.py`), which encrypts on write and decrypts
  when a row is loaded, so code reads and writes plain strings.
- **Authenticator secrets** of staff and customers, in allauth's own table
  ([below](#authenticator-secrets)).

The `Tenant` fields: `acp_bearer_token`, `acs_api_key`, `acs_company_password`, `acs_user_password`,
`ai_api_key`, `box_now_client_secret`, `box_now_webhook_secret`, `cloudflare_api_token`,
`ga4_api_secret`, `meta_capi_access_token`, `mydata_subscription_key`, `resend_api_key`,
`resend_webhook_secret`, `stripe_secret_key`, `vapid_private_key`, `viva_wallet_api_key`,
`viva_wallet_client_secret`, `viva_wallet_webhook_verification_key`.

- Each is stored in a `<name>_encrypted` column, except `ai_api_key`, `mydata_subscription_key` and the
  two `resend_*` fields, which keep their own column name.
- `mydata_user_id` is an identifier, like `acs_user_id`, and stays plaintext.
- `HistoricalTenant` excludes all of them, so no history table holds them.
- **Restore the VAPID pair with the store.** Losing the private key costs every push subscription of the
  store, and each browser must subscribe again.

## The key

`FIELD_ENCRYPTION_KEYS` is a comma-separated list of Fernet keys, read in `src/settings/env.py`. The first
key encrypts and every key decrypts. It is never derived from `SECRET_KEY`, so rotating one does not
touch the other.

- Production and staging refuse to start without it, or with an entry that is not a valid Fernet key.
- Dev and CI fall back to a fixed, insecure key. Data written under it is not protected.
- `tests/settings.py` pins a fixed key.
- Generate one with
  `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- Keep it in the `backend-secrets` SealedSecret and in the operator's own secret store, in every
  namespace, and give it to the PreSync migration hook too.
- **Losing every key loses every secret.** A database backup is useless without it. Merchants can
  re-enter their credentials once the operator tells them to. Nobody with an authenticator app can sign in
  with it until it is removed ([When no key opens one](#when-no-key-opens-one)).

## What to know when you write code

| Fact | Consequence |
|---|---|
| The empty string is never encrypted | `if tenant.stripe_secret_key` and `exclude(field="")` still work |
| Fernet is randomised | A lookup, index or `unique` on a non-empty value never matches. Filter on a plain column and compare in Python, as `src/core/cache/edge.py` does |
| A token no key opens raises `DecryptionError` on load | The `Tenant` row cannot be loaded until the key is back, so a store never runs with ciphertext as its credential |
| Saving a `Tenant` re-encrypts its secrets | A different token for the same plaintext |
| `dumpdata` and serializers read through the model | They give the decrypted `Tenant` value. An authenticator comes out as stored, encrypted |

## Who sees a secret in the admin

- **A store's own team sees none of the platform's fields.** The profile shows only
  `TENANT_SELF_EDITABLE_FIELDS`, the plan and `display_*` rows, so `acp_bearer_token`,
  `cloudflare_api_token` and the `resend_*` fields never appear. The platform operator edits the real
  field.
- **A secret the merchant owns** (Stripe, Viva, ACS, BOX NOW, myDATA, Meta, GA4) is shown in its form to
  that store's Admin and Owner.
- **`ai_api_key` is write-only.** Its input never shows the saved key and a blank input keeps it. A
  view-only page shows `ai_api_key_is_set`. `TenantAdminSerializer` accepts the key without returning it,
  and `ai_api_key_set` says whether one is saved.

## Rotating the key

Do not join steps 1 and 2 in one deploy: while it rolls out, a pod with only `<old>` cannot read what a new
pod wrote under `<new>`.

1. Add the new key **last**: `FIELD_ENCRYPTION_KEYS=<old>,<new>`. Update the `backend-secrets`
   SealedSecret in every namespace and deploy. Every backend and Celery pod can now read both keys, and
   all still write with `<old>`.
2. After that rollout, put the new key **first**: `<new>,<old>`, and deploy again.
3. After that rollout, from a `grooveshop-infrastructure` checkout, run the command below, and again with
   `staging` for its key. Run it twice.

   ```bash
   uv run -q scripts/manage-pod.py production rotate_tenant_secrets
   ```

   It runs in its own pod with the Deployment's keys (`grooveshop-infrastructure/docs/deploying.md`,
   "Running `manage.py`"). It re-encrypts every token an older key wrote: on the `Tenant` rows and on the
   authenticator rows of `public` and of every store's schema, suspended stores included. It prints only
   counts:

   ```text
   Re-encrypted N value(s) across M tenant(s); K already under the primary key.
   Authenticators in S schema(s): re-encrypted N; K already under the primary key.
   ```

4. Remove `<old>` and deploy again. **Do this only after a run that reports nothing re-encrypted.**
   Whatever only `<old>` opens is lost with it.

The command is idempotent. A token no key opens aborts the run, naming the tenant and field, or the schema
and authenticator id, never a value. It reads every value before it writes, so an aborted run changes
nothing. Put the missing key back, or remove that authenticator, and run it again.

## Authenticator secrets

allauth keeps the second factor in `mfa_authenticator.data`: staff rows in `public`, each store's
customers in its own schema.

| Value in the JSON | What it is |
|---|---|
| `secret` | The secret of an authenticator app |
| `seed` | What its recovery codes are made from |
| `migrated_codes` | A list, in place of `seed`, for codes from another system |

These are Fernet tokens. The rest of the JSON (which codes are spent, when they were shown) is plain, and
so is a passkey row, which holds a public key.

- `core.adapter.MFAAdapter` (`MFA_ADAPTER`) encrypts and decrypts, and allauth calls it for every row it
  makes or reads. Write an authenticator only through allauth's classes (`TOTP.activate`,
  `RecoveryCodes.activate`), in tests too. Never fill `data` by hand.
- Loading a row does not decrypt it. Checking a code does, and so does showing or counting recovery codes.
- `src/core/authenticator_secrets.py` is the one place that knows which values are secrets.
- A tenant export (`dumpdata`) carries these rows encrypted, so they work nowhere else. A store that moves
  away has its customers set up their second factor again.
- The staging refresh deletes them ([staging anonymise](staging-anonymise.md)). A customer's own data
  export does not include them.
- allauth's "trust this browser" (`MFA_TRUST_ENABLED`, off) recognises a browser by the stored seed. If
  you switch it on, every rotation makes those browsers ask for a code again.

### Rolling a release back

**Do not roll back past v3.389.1.** An older release does not read the encrypted values, and what it stores
for an authenticator, this release does not read. After a rollback past it, deploy v3.389.1 and, once it
has rolled out, run its `rotate_tenant_secrets` before any newer release.

### When no key opens one

The key is gone, or the stored value is no token of ours. No code can be checked against that row, so none
is accepted for it, and a sign-in is never let through on the password alone. Each try writes one ERROR
line from `core.adapter` with the schema and the row's id.

| Who | What happens |
|---|---|
| Staff | The app and the recovery codes are two rows. A right code for the readable one signs in. Any other code gets "Sign-in is temporarily unavailable, try again shortly." at the admin login, or `503 staff_login_unavailable` at the token endpoint, and counts towards the lockout |
| Staff, own "Two-step verification" page | 503 when the recovery codes cannot be read, which it counts |
| Customers (`/_allauth/`) | `503 temporarily_unavailable` ([error contract](error-contract.md)). allauth stops at the first row it cannot read, so a right code for the other can be refused. A customer with a passkey signs in with that |

**Put the key back if it exists anywhere.** The same app and codes work again. Someone who tried several
times meanwhile may still be refused until the limit ends: up to 15 minutes for staff
(`staff_mfa.LOCKOUT_SECONDS`), 5 for a customer (allauth's `login_failed`). For staff who cannot wait,
`manage.py reset_staff_mfa <email>` ends the limit at once and removes the app, so the next login sets up
a new one.

If the key is lost:

- **Staff**: `manage.py reset_staff_mfa <email>` ([staff identity](api-staff-identity.md)). The next login
  sets up a new app. Someone whose recovery codes can still be read signs in with one and connects another
  app on their own page.
- **Customers**: there is no command. A platform superuser opens the store's admin, System, "MFA
  Authenticators", and deletes the customer's app row **and** recovery codes row. Codes left behind would
  be kept, unreadable, by the next app. The customer then signs in with the password alone and sets up a
  new app. First be sure it is the customer who asks.

## Not covered

Secrets stored elsewhere are not encrypted this way: dj-stripe's `APIKey` and `WebhookEndpoint` rows,
allauth's `SocialApp` and `SocialToken`, and whatever a tenant export writes to disk.
