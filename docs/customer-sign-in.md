# Customer sign-in

How a store's customer stays signed in, signs up and enters codes. Read this before you change allauth
settings or adapters, the API token, sessions, or anything that ends a login. The OpenAPI document of these
routes is in [allauth schema](allauth-schema.md); a staff member's sign-in is in [staff sign-in](staff-sign-in.md).

| File | What it does |
|---|---|
| `src/core/api/tokens.py` | the API token and `session_signs_in` |
| `src/user/services/logins.py` | what ends with a login, and the lock order |
| `src/core/session_store.py` | session keys |
| `src/user/signup_views.py`, `kept_signup.py` | a sign-up waiting for its code |
| `src/user/code_resend.py`, `code_attempts.py` | codes sent again, daily limits |
| `src/user/phone_route.py`, `passkey_signup.py` | two allauth views we replace |

## A token works only while its login exists

The API token (`meta.access_token`) belongs to the session it was given with (`X-Session-Token`). A
`user.LoginToken` row links them, and one session has one token. Every request with the token looks the
session up (`session_signs_in`, one query): its `django_session` row must exist, not be expired, and still
sign the customer in. Otherwise the answer is 401, however the session ended:

- signed out, or ended from another session, or with all of them;
- run out, or replaced by another customer's sign-in in the same session;
- the password was set, changed, reset or re-hashed since, or the account is not active.

A token with no link is refused too.

### Every sign-in brings a token

An answer with `meta.is_authenticated` carries `meta.access_token` when the session has no token
(`populate_response_meta`). That happens when the same customer signs in again (a provider sign-in makes a new
session and ends the old), when the customer's eleventh sign-in took the oldest login's token
(`TOKEN_LIMIT_PER_USER`, 10), and when the token ran out while the session goes on. Of two concurrent answers
one brings it, and it takes no other login's place. Clients read tokens from these answers only, apart from a
[changed email address](#changing-the-email-address).

### How long

| Rule | Value |
|---|---|
| a token is renewed by use | at most once a day, to 7 days from then and 30 from sign-in, moving the session row with it (`renew_token`) |
| knox skips a renewal adding less than a day | a daily customer signs in again during the thirtieth day |
| a customer who stays away | gets new tokens as long as the session row lasts: 14 days from its last save, never past 30 from sign-in |
| the age | counts from the last sign-in (`created_at` of allauth's session row) |

A passkey used over a signed-in session starts the age anew, for the session's token too. A changed email
address does not: its code proves the new mailbox and asks for no fresh confirmation
(`ACCOUNT_REAUTHENTICATION_REQUIRED` is off).

### The session keeps its key

A customer's session keeps its key from sign-in to end. When `SECRET_KEY` was replaced and the old one is in
`SECRET_KEY_FALLBACKS`, Django checks the session against the old key once more and asks for a new name.
`core.session_store` keeps the name (it is random and signed with nothing), and the first request saves the
session with the new hash. Two requests at once save the same; a failed one leaves it to the next.

- Only a request that comes with the session saves the new hash: allauth's API with `X-Session-Token`, or a
  page with the cookie. A `Bearer` request does not, though it keeps the session alive.
- A login that made no such request while the old key was accepted ends with it. So keep
  `SECRET_KEY_FALLBACK` for 30 days: no login gets older without a new sign-in (`KNOX_ABSOLUTE_MAX_AGE`), which
  hashes with the new key.

A staff member's session does get a new key in the admin when they change their password or second factor, so
a cookie copy is left behind. What names the session by key moves with it, in a receiver of
`session_key_changed`. A new field holding a session key fails `tests/unit/core/test_session_key_fields.py` until
that is decided.

### Order of the locks

Whatever ends, moves or dates a login, or gives it a push device, locks in one order (`user.services.logins`):

1. the account row (of several accounts, the lower id first);
2. the session's API token, then its `user.LoginToken` link;
3. the session's `django_session` row;
4. what names the session by its key: allauth's row of it, the push devices.

A path leaves out what it does not touch and never goes back. The row of a signed-in session goes, or gets a
new key, only under the account lock (`session_row_changing`). A sign-in over somebody else's session takes both
accounts first (`UserAccountAdapter.login`).

Three paths do not follow it:

- an answer that gives a session a token takes no account lock, and keeps the rest of the order;
- a sign-in as someone else carrying a session that signs nobody in any more: Django ends it as it reads it,
  so that account comes first whatever its id. It can cross only a holder of both (such as an admin deleting
  several logins), and PostgreSQL stops one;
- allauth's clean-up of the session list, which deletes rows whose session is gone.

### What else follows the login

- The shopping assistant's [cart token](cart-agent-token.md) asks the same question.
- An open notification socket belongs to the session: it goes on when the token is replaced, limited away or
  expired, and ends 30 days after sign-in. It checks when it joins and when an ending tells it to
  (`push_force_logout`), closing with 4003. After a silent ending (a session that ran out, a deactivation) it
  checks at the next ping or message, at most once per `NOTIFICATION_LOGIN_LOOK_SECONDS` (20). So a message
  reaches it at most 20 seconds after the ending, and one that pings every 30 seconds closes within 50. A check
  that fails (database away) keeps the socket.
- `UserSessionsAdapter` and the `user_logged_out` receiver delete the ending session's token (`clear_up`), so
  ended ones do not use up the limit; the weekly clean-up removes the rest. No refusal waits for it.
- A request whose session ends while it runs answers 410 and changes nothing where the view is atomic (all but
  those waiting on a provider, `urls._atomic`). Another fault while saving the session is a 500 and ends
  nothing.
- **In the admin**, deleting "API Tokens" or "User Sessions" rows ends the login they belong to; a token with no
  session is only deleted. Neither can be added there. On the platform admin a "User Sessions" row is a staff
  member's.
- AI agents the customer connected keep their own tokens after a sign-out: they belong to the account, not a
  browser.

## Changing the email address

`ACCOUNT_CHANGE_EMAIL` is on: a confirmed address replaces the one before. The change ends every login of the
customer but the one that made it (from allauth's `email_changed` signal).

- The confirming session goes on with a **new** API token in `meta.access_token` of that answer
  (`POST …/auth/email/verify`, or `PATCH …/account/email` choosing another verified address). The old token is
  refused. `X-Session-Token` is unchanged.
- Every other session (410), API token, WebSocket ticket and AI agent token ends, and their sockets close.
- A request with no signed-in app session of that customer (a sign-up confirming, allauth's pages) gets no
  token; a password reset finished in a signed-in session gets none either, and ends that session.
- Choosing the address already primary ends nothing.

A password set, changed or reset ends every login, the caller's included
(`ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE`). Adding an address another account holds answers like a free one: its code
goes to that mailbox, and only entering it says `email_taken`.

## A sign-up is kept until its code is entered

A sign-up answers 401 with the flow `verify_email` pending. The account is made when the code mailed to the
address is entered (`POST …/auth/email/verify`, or allauth's `/accounts/confirm-email/`), with a password, a
passkey or a provider alike, so a sign-up's address is always proven. A provider that vouches for the address
needs no code and signs in at once.

- **Kept in Redis** under a random name: the address, the code, the password hash, and what the sign-up was
  read with (marketing refusal, language, referral code, page to return to). The session holds the name.
- **Lifetime:** five minutes from the last mail (`ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT`). Then every call
  answers 409. With Redis down a sign-up answers 503.
- **Mail:** an address with an account gets `account_already_exists` and no code; any other gets the code.
- **Until then there is no account:** a sign-in, reset or code for the address finds none. A second sign-up in
  another browser gets its own code; the first entered makes the account and the other answers `email_taken`.
- **Entering the code** makes the account and allauth continues: proves the address, signs in, or asks for the
  passkey. `user_signed_up` receivers run then, with what the sign-up was kept with; whether the visitor allows
  advertising is what the code's request says. `meta.signed_up` comes with the first signed-in answer.
- `POST …/account/email` and "Use a different email address" meanwhile correct the address, at most
  `ACCOUNT_EMAIL_VERIFICATION_SUPPORTS_CHANGE` (2) times, then 409.

These views are in `src/user/signup_views.py`, mounted ahead of allauth's. An account with an unproven address
(from before, or made by staff) follows allauth's own path: signs in, gets a code, can correct the address.

## A code sent again

Sign-in, verification and reauthentication codes live five minutes from when sent
(`ACCOUNT_LOGIN_BY_CODE_TIMEOUT`, `ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT`), and a replacement gets its
own five. allauth counts from the first, so the views that replace a code are ours
(`src/user/code_resend.py`, mounted ahead). They also restart the time of the sign-in waiting for that code.
Resends, corrected addresses and wrong attempts stay counted by allauth: a new code does not reset them.

## Daily limits on codes

Beside allauth's attempts per code, an address takes a number of **wrong** codes a day across codes, sessions
and callers (`src/user/code_attempts.py`, `CODE_ATTEMPTS_PER_DAY`). A right or empty entry does not count.

| Purpose (limit) | Codes | 429 past the limit on |
|---|---|---|
| `sign_in` (20) | sign-in | `POST …/auth/code/confirm`, `request`, `resend` |
| `prove_address` (15) | proving an address: a sign-up, an unproven account, a new address | `…/auth/email/verify` (GET too) and `resend`; a sign-up with the address, a correction to it, `POST …/account/email`, and signing in to an account yet to prove it |
| `reauthenticate` (20) | confirm it is you | `…/auth/reauthenticate/code/confirm`, `request`, `resend` |

- The answer is the same for an address with an account and without: 429 `code_attempts_used_up`, and no code
  is mailed. allauth's pages say the same (`429.html`).
- Sign-ups send an address at most `SIGN_UP_MAILS_PER_DAY` (10) mails, then 429 `sign_up_mails_used_up`. The last
  code works until its time ends.
- The day ends 24 hours after the first count. Password, passkey and provider sign-in and password reset work
  meanwhile.
- One `WARNING` a day per address and limit, with a hash of the address.

To lift an address's limits early, for a customer who asks, in their store:

```bash
uv run python manage.py clear_address_limits <email> --tenant <schema>
```

It clears the three code counts and the sign-up mail count and names those that had one. A sign-up address has
no account, so this is a command, not an admin action.

## Reauthentication

A call that needs a recent proof of identity (managing a second factor) answers 401 with the ways this
customer can give it (`data.flows`):

| Flow | For |
|---|---|
| `reauthenticate` | a customer with a usable password |
| `reauthenticate_by_code` | a code to a verified address (in `recipients`): `POST …/auth/reauthenticate/code/request`, `confirm`, `resend`. Every customer has it. While a code is pending the flow has `is_pending: true` |
| `mfa_reauthenticate` | a customer with an authenticator |

The code mail is its own type, `account.reauthentication_code`, so it does not call itself a sign-in code. Its
limits are allauth's `request_login_code` limit per address, the two code attempt and resend settings, and the
per-IP rules. A customer with none of the three is refused; a signed-in one always has a verified address, so
the code is always a way.

Account deletion (`user.views.account`) is a REST call with a Knox token and no session. It names the allauth
session in `X-Session-Token` and reads the reauthentication there (`_reauthentication_required`), never in another
customer's session. Without the header it is checked on its own session, where only records written for this
customer count, so a stolen token cannot borrow someone else's confirmation. Its refusal is a 403
`reauthentication_required` with the same `flows`.

## Two allauth views we replace

- **The phone route.** No store uses phone numbers and allauth cannot leave out `…/account/phone`. Its view
  raised for signed-in and some visitor requests. `src/user/phone_route.py` answers the customer 403 and those
  visitors 401; a visitor's GET (401) and POST (409) are allauth's. The document does not list the 403.
- **Passkey sign-up with none waiting.** `PUT …/auth/webauthn/signup` answers the documented 409
  (`src/user/passkey_signup.py`).
