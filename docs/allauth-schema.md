# allauth headless OpenAPI document

`allauth-schema.yml` (repository root) is the OpenAPI document of the
`/_allauth/app/v1/*` API that the storefront proxies for sign-in, sign-up,
two-factor, passkeys, email, password and connected accounts. The storefront
generates its all-auth parsers from it next to `schema.yml`, so it writes none
of them by hand.

## Where it comes from

allauth ships a hand-maintained specification and adapts it to the project at
call time (`allauth.headless.spec.internal.schema.get_schema`): it keeps the
paths of the configured `HEADLESS_CLIENTS`, pins the single client, and takes
the user object and the signup fields from our adapter, settings and signup
form. `manage.py allauth_schema` writes that result:

```bash
uv run python manage.py allauth_schema        # rewrites allauth-schema.yml
```

`get_schema()` roots its paths at the URL of allauth's own `openapi.yaml`
route, which is mounted only when `HEADLESS_SERVE_SPECIFICATION` is on. The
command turns the setting on for that one call; **it is never on in a running
deployment**, so the specification is not served on any store's host.

## What keeps it true

* CI regenerates it and fails when the committed file differs structurally
  (`allauth-schema.yml is up to date`), and the `API contract` workflow runs
  `oasdiff breaking` on it exactly as on `schema.yml`.
* `tests/integration/user/test_allauth_response_contract.py` drives our real
  endpoints (configuration, session, login, signup, login code, second factor,
  authenticators, email, providers, sessions) and validates each status and
  body against the file. The upstream document cannot know our
  `TenantHeadlessAdapter`, `SessionTokenStrategy` or settings, so where it and
  the endpoint disagree the endpoint wins and the disagreement is fixed:
  * `TenantHeadlessAdapter.get_user_dataclass` makes `username` optional: a
    customer who signs up by email has none, and `serialize_user` drops blank
    values, while allauth's dataclass says it is required.
  * the command lists every `allauth.headless.constants.Flow` value in
    `Flow.id`: the upstream enum omits `mfa_login_webauthn`,
    `mfa_signup_webauthn`, `mfa_trust` and `password_reset_by_code`, which
    responses carry.

Everything else the real endpoints disagree on is a correction in
`src/core/allauth_spec_corrections.py`, applied by the command, each naming the
allauth source it was read from: `Flow.id` lists every flow and `Flow.providers`
the provider ids of a provider flow, `meta.is_authenticated` is nullable (null
for an expired session), `meta.signed_up` is ours (`true` once, on the first
signed-in answer of the session that created the account;
from `TenantHeadlessAdapter.populate_response_meta` and the `user_signed_up` receiver
in `src/user/signals.py`, through `src/user/signup.py`; the storefront tells a GA4
`sign_up` from a `login` by it), `meta.signed_up_event_id` beside it is ours too (the
id of the Meta event the server sends for that sign-up, there only when it sends one:
[`docs/meta-capi-browse-events.md`](meta-capi-browse-events.md)), the passkey signup
answers creation options, not request options, `OptionalTimestamp` is really nullable
(upstream put `nullable` beside a `$ref`, where OpenAPI 3.0 ignores it),
`mfa.passkey_login_enabled` and `account.authentication_method` are declared, `POST .../recovery-codes`
answers 200, and our own `GET .../totp/svg` (`core.views.ManageTOTPSvgView`) is
added; `X-Session-Token` is a security scheme (`SessionToken`) in allauth 65.22 and
later, so our `totp/svg` operation copies the `security` of the status
operation rather than a header parameter. Every operation may also answer 503 `UnavailableResponse`
(`temporarily_unavailable`): with Redis unreachable a security control (a rate
limit, TOTP replay protection) refuses the call rather than lift itself
(`src/core/middleware/strict_cache.py`, the rule beside `STRICT_KEY_PREFIXES`
in `src/core/cache_backend.py`), and so does an authenticator no key opens
([`docs/secret-encryption.md`](secret-encryption.md)). The contract test also
fails on any key an endpoint serves that the document does not declare.

`BaseSignup.marketing_opt_out` (optional) comes from our sign-up form
(`ACCOUNT_SIGNUP_FORM_CLASS`, `src/user/signup_form.py`), which allauth writes
into the document itself: the new customer refuses the marketing email sent
without consent (see Opt-out in [`docs/emails/sending.md`](emails/sending.md)).
The sign-up, passkey sign-up and provider sign-up bodies all take it, in snake
case like every field of this API. A provider's token has no such body: its
request says the same in the header `X-Marketing-Opt-Out`, which, like
`X-Referral-Code`, is not in the document.

A new correction is a hook on the adapter where allauth offers one, otherwise
an entry in `CORRECTIONS`, and in both cases a case in the contract test that
fails without it.

## A token works only while its login exists

The API token (`meta.access_token`) belongs to the session it was given with
(`X-Session-Token`). A row of `user.LoginToken` links the two, written with the
token, and one session has one token. Every request with the token looks the
session up (`core.api.tokens.session_signs_in`, one query): its row in
`django_session` exists and has not expired, and it still signs the customer in, as
Django decides it for the session's own requests. Otherwise the answer is 401,
however the session ended:

* signed out, or ended from another one, or with all of them;
* run out, or replaced by another customer's sign-in in the same session;
* refused, because the account's password was set, changed, reset or hashed anew
  since, or the account is not active.

A token with no link is refused too.

**Every sign-in brings a token.** An answer that says the customer is signed in
(`meta.is_authenticated`) carries `meta.access_token` when the session has no token
that is there (`TenantHeadlessAdapter.populate_response_meta`): where the same
customer signed in once more, by a provider for one, which makes a new session and
ends the one before; where the customer's eleventh sign-in took the oldest login's
token (`TOKEN_LIMIT_PER_USER`); and where it ran out while the session goes on. Of two
answers at once one brings it. Such a token takes no other login's place. Clients read
tokens from these answers alone, so no other brings one, the changed email address below
excepted.

**How long.** The token is renewed by use, once a day at most, to seven days from
then and to thirty from the sign-in, and the session's row is moved with it
(`BoundedTokenAuthentication.renew_token`). knox skips a renewal that adds less than
a day, so a customer who comes every day signs in again in the course of the
thirtieth day. One who stays away goes on with a new token as long as the session's
row lasts, fourteen days from the last time it was saved, and never past thirty days
from the sign-in. Every token of a session counts its age from the last sign-in
(`created_at` of allauth's row of the session): a passkey used over a session that is
signed in starts it anew, for the token the session has too; a changed email address
does not, since its code proves the new mailbox and allauth asks for no fresh
confirmation of the person (`ACCOUNT_REAUTHENTICATION_REQUIRED` is off).

**The session's name stays.** A customer's session keeps its key (`X-Session-Token`)
from the sign-in to its end. When the secret key was replaced and the former one is still
accepted (`SECRET_KEY_FALLBACKS`), Django checks the session against the former key once
more and asks for a new name. The name is random and signed with nothing, so
`core.session_store` keeps it, and the first request saves the session with the hash that
goes with the new secret key: the answer brings no new token, and of two such requests at
once both save the same. If that request fails, the next one saves it.

Only a request that comes with the session itself saves the new hash: allauth's API with
`X-Session-Token`, and a page with the session's cookie. A request with the API token
(`Authorization: Bearer`) does not, although it keeps the session alive, and neither does
the list of sessions for the others in it. A login that made none of the first kind while
the former key was accepted ends when that key goes, its API token included. So
`SECRET_KEY_FALLBACK` stays for 30 days after the replacement: no login gets older than
that without a new sign-in (`KNOX_ABSOLUTE_MAX_AGE`), which makes its hash with the new key.

A staff member's session gets a new key in the admin when they change their password or
their second factor, so that a copy of their cookie is left behind. What names it by the
key moves with it, in the same transaction, in a receiver of
`core.session_store.session_key_changed`; a new field that holds a session's key fails
`tests/unit/core/test_session_key_fields.py` until that is decided. One that was ended
meanwhile gets no new key.

**The order of the locks.** Whatever ends, moves or dates a login, or gives it a push
device, locks in one order, written down in `user.services.logins`:

1. the account's row, and of several accounts the one with the lower id first;
2. the session's API token, then its link (`user.LoginToken`);
3. the session's row in `django_session`;
4. what names the session by its key: allauth's row of it, the push devices.

For one session a path leaves out what it does not touch and never goes back, so of two
at once one waits for the other. The row of a signed-in session goes, or gets a new key (a
staff member's), only under the account's lock: the session engine sends
`core.session_store.session_row_changing` before it touches the row. A sign-in over
somebody else's session ends that one, and takes both accounts first
(`UserAccountAdapter.login`).

What does not follow the order:

* An answer that gives a session a token does not take the account. It touches one session
  only, and keeps to the rest of the order.
* A sign-in as somebody else that carries a session which signs its own customer in no
  longer (from before a new password). Django ends that session as it reads it, before the
  request says who signs in, so that customer's account comes first whatever its id. It
  can cross only what holds both accounts, such as a deletion of several logins in the
  admin, or a second such sign-in the other way round. PostgreSQL then stops one of them.
* allauth's own clean-up of the list of sessions, which deletes rows whose session is gone.

The shopping assistant's cart token ([`docs/cart-agent-token.md`](cart-agent-token.md))
asks the same. An open socket belongs to the session: it asks whether that signs the
customer in, whatever token the session has by now, so it goes on when the token
was replaced, taken by the limit or ran out, and ends thirty days after the sign-in as the
token does. It asks when it has joined its group and
when a sign-out or another ending tells the customer's sockets to look (`push_force_logout`), and closes
with 4003. After an ending that tells nobody (a session that ran out, a deactivated
customer) it asks at the next ping or before the next message, at most once in
`NOTIFICATION_LOGIN_LOOK_SECONDS` (20):

* a message reaches the socket at most 20 seconds after such an ending;
* a socket that pings, every 30 seconds as the storefront's does, is closed at most 50
  seconds after it; one that sends no ping stays open until the next message for it,
  which it does not get.

A look that fails (the database is away) says nothing of the login: the socket stays and
goes on, and the next look due asks again.

`UserSessionsAdapter` and the `user_logged_out` receiver delete the token of a
session that ends (`user.services.logins.clear_up`), so that ended ones do not use
up the customer's limit; the weekly clean-up deletes what is left. No refusal waits
for either. Two endings at once wait for each other. A request whose own session is
ended while it runs answers the 410 that its next one gets, and changes nothing where
the view runs in a transaction (all but those that wait on a provider, `urls._atomic`).
Another fault while the session is saved is a 500 and ends nothing.

**In the admin,** deleting a row of "API Tokens" or "User Sessions", or a selection of
them, ends the login it belongs to in the same way (`admin.system`); a token that no
session has is only deleted. Neither is added there: a sign-in alone makes one. On the platform's admin a row of "User Sessions" is a staff
member's, and their session ends on whichever host it is.

The AI agents the customer connected hold tokens of their own, which a sign-out
leaves: they belong to the account, not to a browser.

## Changing the email address

`ACCOUNT_CHANGE_EMAIL` is on: a confirmed address replaces the one before it.
The change ends every login of the customer but the one that made it
(`src/user/services/logins.py`, from allauth's `email_changed` signal):

* The session that confirmed the address goes on. Its API token is replaced, and
  the new one is `meta.access_token` on the answer to that same request, as on a
  sign-in: `POST .../auth/email/verify`, and `PATCH .../account/email` when the
  customer picks another of their verified addresses. The client stores it; the
  old token answers 401 from then on. `X-Session-Token` stays the same.
* Every other session (410), API token, WebSocket ticket and AI agent token of
  the customer ends. A session ends in the cache at the commit too
  (`src/core/session_store.py`, the project's `SESSION_ENGINE`). Their sockets
  close; those of the session that goes on stay open.
* A request with no signed-in app session of that customer (a sign-up confirming
  its address, allauth's own pages) gets no token from the change; the sign-up's
  sign-in brings its own. A password reset finished in a signed-in session gets
  none either: it ends that session.
* Choosing the address that is primary already ends nothing.

A password set for the first time, changed or reset ends every login, the
caller's included (`ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE`), and the customer signs in
again.

An address another account holds answers the add as a free one does. Its code
goes to that mailbox, and only entering it says `email_taken`.

## A sign-up is kept until its code is entered

A sign-up answers 401 with the flow `verify_email` pending, and its account is made
when the code mailed to the address is entered (`POST .../auth/email/verify`, or
allauth's page `/accounts/confirm-email/`): with a password, a passkey or a
provider alike. An address of a sign-up is therefore always a proven one. A
provider that vouches for the address needs no code, and signs in at once.

* **Where it is kept** (`src/user/kept_signup.py`): an entry in Redis under a random
  name, with the address, the code, the password as its hash, and what the sign-up
  was read for (the refusal of marketing mail, the language, the referral code, the
  page to go back to). The session holds the name, and allauth's pending sign-in with no customer in it.
* **How long:** as long as its code, five minutes from the last mail
  (`ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT`). Then every call answers 409 and
  nothing of the sign-up is left. With Redis unreachable a sign-up answers 503.
* **The mail:** an address that has an account gets the mail that says so
  (`account_already_exists`) and no code; any other gets the code.
* **Meanwhile there is no account:** a sign-in, a password reset or a sign-in code
  for the address finds none. A second sign-up with it, in another browser, gets a
  code of its own; the first code entered makes the account, and the other answers
  `email_taken`.
* **The code entered** makes the account, and allauth goes on from there as it does
  for one that exists: it proves the address, signs in, or asks for the passkey.
  The receivers of `user_signed_up` run then, on a request that carries what the
  sign-up was kept with; whether the visitor allows advertising is what the request
  with the code says. `meta.signed_up` comes with the first answer that signs the
  customer in: that one, or the passkey's.

`POST .../account/email` meanwhile, and "Use a different email address" on the page,
correct the address, and work like that signed-in change: any address is taken and
answered with that address, not yet verified. At most
`ACCOUNT_EMAIL_VERIFICATION_SUPPORTS_CHANGE` corrections, then 409.

The views are in `src/user/signup_views.py`, mounted ahead of allauth's. An account
that exists with an address nobody proved (one from before, or made by staff) goes
on by allauth's own path: it signs in, is sent a code, and can correct its address.

## A code sent again

A sign-in, verification or reauthentication code lives five minutes
(`ACCOUNT_LOGIN_BY_CODE_TIMEOUT`, `ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT`)
from the moment it is sent, and one that replaces it (a resend, or a corrected
address during sign-up) gets five minutes of its own. allauth counts them all
from the first, so its views that replace a code are mounted from
`src/user/code_resend.py`, ahead of allauth's own. They also start the time of
the sign-in that waits for that code again (allauth's `LOGIN_TIMEOUT`), and of no
other. The number of resends, of corrected addresses and of wrong attempts stays
allauth's, per process: a new code does not reset them.

## Daily limits on the codes of an address

Beside allauth's attempts per code, an address takes a number of wrong codes in a
day, across codes, sessions and callers (`src/user/code_attempts.py`,
`CODE_ATTEMPTS_PER_DAY`). A right code is not counted, nor an empty entry. Each purpose has its own
count:

| Purpose | The codes | Past the limit, 429 |
|---|---|---|
| `sign_in` | the sign-in code | `POST .../auth/code/confirm`, `.../request`, `.../resend` |
| `prove_address` | every code that proves an address: a sign-up's, an unproven account's, a customer's new address | `.../auth/email/verify` (`GET` too) and its `/resend`; a sign-up with the address, a correction to it, adding it to an account (`POST .../account/email`), and the sign-in of an account that has yet to prove it |
| `reauthenticate` | the code that confirms it is you | `.../auth/reauthenticate/code/confirm`, `.../request`, `.../resend` |

* The answer is the same for an address with an account and one without, whatever the
  code: 429 with the error `code_attempts_used_up` and a sentence, and no code is
  mailed. allauth's pages say the same (`src/core/templates/429.html`, which its own
  limits show too).
* Sign-ups send an address at most `SIGN_UP_MAILS_PER_DAY` mails; then 429 with
  `sign_up_mails_used_up`. The last code goes on until its time ends.
* The day ends 24 hours after the first one counted. A customer signs in with a
  password, a passkey or a provider meanwhile, and a password reset works.
* One `WARNING` a day per address and limit says so in the log, with a hash of the
  address.

**To lift the limits of one address** before the day ends, for a customer who asks,
in the store they shop at:

```bash
python manage.py clear_address_limits customer@example.com --tenant <schema>
```

It clears the three counts of codes and that of the sign-up mails, and names those
that had one. A sign-up address has no account, so this is a command and not an
action on the customer's page in the admin.

`RateLimitResponse` declares the optional `errors` for it; the per-IP limits of
`src/core/middleware/allauth_ratelimit.py` answer with the same shape and the code
`too_many_requests`.

## The phone number route

No store uses phone numbers, and allauth has no setting that leaves out
`.../account/phone`. Its view raised for every request of a signed-in customer and
for a visitor's PUT, PATCH, DELETE, HEAD or OPTIONS. `src/user/phone_route.py`
answers the customer 403 and those visitor's requests 401, as the email route does;
a visitor's GET (401) and POST (409) are allauth's. The document keeps what allauth
writes about the route, so it does not list the 403.

## A passkey sign-up that is not pending

`PUT .../auth/webauthn/signup` without a passkey sign-up waiting for its credential
answers the documented 409 (`src/user/passkey_signup.py`); allauth's view raised.

## Reauthentication

A call of allauth's that needs a recent proof of identity (managing a second
factor) answers 401 with the ways this customer can give it, `data.flows`,
from
`allauth.account.internal.flows.reauthentication.get_reauthentication_flows`:

* `reauthenticate`: a customer with a usable password.
* `reauthenticate_by_code`: a code mailed to a verified address of the
  customer, listed in the flow's `recipients`. `ACCOUNT_REAUTHENTICATION_METHODS`
  is left at allauth's default (`password`, `code`, `mfa`), so every
  customer has it, one without a password included. `POST
  .../auth/reauthenticate/code/request` (`email`), `.../confirm` (`code`) and
  `.../resend`; while a code is pending the flow carries `is_pending: true`.
  The mail is a type of its own, `account.reauthentication_code`
  (`UserAccountAdapter.send_mail`), so it does not call itself a sign-in code.
  Its limits are allauth's per-address `request_login_code` limit, `ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS` and
  `ACCOUNT_LOGIN_BY_CODE_SUPPORTS_RESEND`, and the per-IP rules in
  `core.middleware.allauth_ratelimit`.
* `mfa_reauthenticate`: a customer with an authenticator.

The storefront's account deletion (`user.views.account`) is a REST call
authenticated by a Knox token, which carries no session: it names the allauth
app session the customer signed in with in `X-Session-Token`, and the view
reads the reauthentication there (`_reauthentication_required`), never in a
session of another customer. A request without it is checked on its own
session, where allauth counts only the records written for this customer, so
a stolen token cannot borrow someone else's fresh confirmation. Its refusal is a 403 `reauthentication_required`
with the same `flows`, so the storefront sends the customer to confirm it is
them and back.

A customer with none of them (no password, no authenticator, no verified
address) is refused: allauth up to 65.21 counted such a customer as always
freshly reauthenticated, 65.22 denies. A customer who is signed in always has
a verified address (an account whose address is unverified cannot sign in),
so the code is always a way.

`AuthenticationMethod` keeps the titles its two code entries had before 65.22
(`keep_the_code_methods_titles`): a consumer's contract check pairs the entries
of a `oneOf` by title, and a renamed one reads as removed and added. Its
provider entry does not require `reauthenticated`
(`free_the_provider_method_of_reauthenticated`): allauth records a provider
sign-in and a provider sign-up with `method`, `at`, `provider` and `uid` only
(`socialaccount/internal/flows/login.py`), so every answer after one broke the
document as allauth wrote it.
