# The allauth headless OpenAPI document

`allauth-schema.yml` (repository root) describes the `/_allauth/app/v1/*` API that the storefront proxies for
sign-in, sign-up, two-factor, passkeys, email, password and connected accounts. The storefront generates its
all-auth parsers from it next to `schema.yml` and writes none by hand. Read this before you change the
headless adapter, `ACCOUNT_SIGNUP_FIELDS`, the signup form or the allauth version. How sign-in behaves
(tokens, sign-up, codes) is in [customer sign-in](customer-sign-in.md).

## Regenerate it

allauth ships a hand-maintained specification and adapts it at call time
(`allauth.headless.spec.internal.schema.get_schema`): it keeps the paths of the configured
`HEADLESS_CLIENTS` and takes the user object and signup fields from our adapter, settings and signup form.

```bash
uv run python manage.py allauth_schema        # rewrites allauth-schema.yml
```

The command turns `HEADLESS_SERVE_SPECIFICATION` on for that one call, because `get_schema()` roots its paths at
allauth's `openapi.yaml` route. **It is never on in a running deployment**, so no store's host serves the
specification.

## What keeps it true

- CI regenerates it and fails on a structural difference ("allauth-schema.yml is up to date"), and the
  `API contract` workflow runs `oasdiff breaking` on it as on `schema.yml`.
- `tests/integration/user/test_allauth_response_contract.py` drives our real endpoints and validates every
  status and body against the file. It fails on a key the document does not declare. **Where the endpoint and
  the upstream document disagree, the endpoint wins** and the document is corrected.
- Corrections live in `src/core/allauth_spec_corrections.py`, applied by the command, each naming the allauth
  source it was read from.

To add a correction, use an adapter hook where allauth offers one, otherwise an entry in `CORRECTIONS`. Either
way add a case to the contract test that fails without it.

## What the corrections say

| Subject | What we state, and why |
|---|---|
| `username` | optional (`TenantHeadlessAdapter.get_user_dataclass`): an email sign-up has none and blanks are dropped |
| `Flow.id`, `Flow.providers` | every `Flow` value (the upstream enum misses some that responses carry), and the provider ids of a provider flow |
| `meta.is_authenticated` | nullable: null for an expired session |
| `meta.signed_up` | ours. `true` once, on the first signed-in answer of the session that created the account (`populate_response_meta` and the `user_signed_up` receiver, through `src/user/signup.py`). The storefront tells a GA4 `sign_up` from a `login` by it |
| `meta.signed_up_event_id` | ours: the id of the Meta event sent for that sign-up, only when one is sent ([Meta CAPI](meta-capi-browse-events.md)) |
| passkey signup | answers creation options, not request options |
| `OptionalTimestamp` | really nullable: upstream puts `nullable` beside a `$ref`, which OpenAPI 3.0 ignores |
| `mfa.passkey_login_enabled`, `account.authentication_method` | declared |
| `POST …/recovery-codes` | answers 200 |
| `GET …/totp/svg` | ours (`core.views.ManageTOTPSvgView`). It copies the status operation's `security`, since `X-Session-Token` is a scheme (`SessionToken`) |
| any operation | may answer 503 `temporarily_unavailable`: with Redis unreachable a security control refuses rather than lift itself (`src/core/middleware/strict_cache.py`, the rule beside `STRICT_KEY_PREFIXES` in `src/core/cache_backend.py`), and so does an authenticator no key opens ([secret encryption](secret-encryption.md)) |
| reauthentication | `AuthenticationMethod` keeps the titles its two code entries have, because a contract check pairs `oneOf` entries by title. The provider entry does not require `reauthenticated`, which allauth does not record for a provider |

`BaseSignup.marketing_opt_out` (optional) comes from our signup form (`ACCOUNT_SIGNUP_FORM_CLASS`), which
allauth writes into the document. The new customer refuses marketing email sent without consent
([opt-out](emails/sending.md)). The sign-up, passkey sign-up and provider sign-up bodies take it. A provider's
token has no such body: it sends the header `X-Marketing-Opt-Out`, which, like `X-Referral-Code`, is not in the
document. `RateLimitResponse` declares optional `errors` for the [daily limits](customer-sign-in.md#daily-limits-on-codes)
and the per-IP limits of `src/core/middleware/allauth_ratelimit.py` (code `too_many_requests`).
