# Staff sign-in

How the admin and the staff token endpoint sign a staff member in: the second factor, what ends with it,
the attempt limits and the password reset. Read this before you change any of them. What a signed-in staff
member may do is in [API staff identity](api-staff-identity.md).

| File | What it does |
|---|---|
| `admin.forms.PlatformAdminAuthenticationForm` | the admin login (platform admin, store admin, staff connect host) |
| `src/admin/staff_mfa.py`, `staff_mfa_page.py` | the second factor and the page that changes it |
| `src/tenant/staff_login_limits.py` | attempt limits |
| `src/admin/password_reset.py` | forgotten password |
| `src/tenant/management/commands/changepassword.py`, `reset_staff_mfa` | recovery from a terminal |

## The second factor

Every staff sign-in asks **everyone** (Owner, Admin, Staff, superuser) for a second factor after the
password. No setting or account skips it. A session of `PlatformStaffBackend` is made by this form alone,
so it stands for both factors. WebAuthn and passkeys are not offered for the admin login.

- The factor is an authenticator (TOTP) code or an unused recovery code, checked with allauth's `allauth.mfa`
  helpers (validation, replay protection, recovery codes). `allauth.mfa` is in `SHARED_APPS` too, so the rows sit
  in `public`, with the secret and recovery seed encrypted ([secret encryption](secret-encryption.md),
  "Authenticator secrets").
- The password is posted once. The form keeps a pending sign-in in the session (`PENDING_SESSION_KEY`: user,
  step, hash of the proven password, the account's authenticator row ids, start) under a new session key.
- Steps: `password` → `code` (enrolled), or `password` → `enrol` → `recovery` (not enrolled). A step change is not
  an error; only a wrong password or code, a lockout or expiry is.
- The pending sign-in ends on success, on "use another account", on expiry
  (`STAFF_MFA_PENDING_SIGN_IN_SECONDS`, 600, restarted each step), when the password or authenticator rows
  change, and when another password is submitted. It cannot be replayed or inherited by another user.
- The session key carries the number of the state's shape, so bump it when the shape changes.

**First login enrols.** The account is shown a secret (QR and text) and enters a code. A right code activates
the authenticator (the first enrolment of an account stands; another under way starts again) and shows ten
recovery codes once; confirming them completes the same sign-in. The enrolling code is spent. Unconfirmed
recovery codes are read from their row, so a reload keeps them.

**Guessing is bounded.** Five code attempts per user in fifteen minutes, then even a right code is refused.
The attempt is counted **before** the code is checked (`staff_mfa.register_attempt`), so parallel requests
each get their own number. A right code clears the count. It is shared by the admin login and the token
endpoint and kept under a `global:strict:` key, so every host draws on one allowance and a cache that cannot
count stops the sign-in.

**The token endpoint asks the same factor.** `POST /api/v1/platform/auth/login` takes `email`, `password` and
`code`, checked by `staff_mfa.verify_second_factor` with the same lockout.

| Answer | Means |
|---|---|
| `401 mfa_code_required` | no code sent |
| `401 mfa_wrong_code` | wrong code |
| `403 mfa_enrolment_required` | not set up: sign in to the admin once to enrol |
| `429 mfa_locked` | too many attempts |

A token already issued keeps working until the account's app or password changes.

**Lost authenticator and recovery codes:** `manage.py reset_staff_mfa <email>` removes the authenticators and
any lockout, ends the account's sessions and tokens ([below](#what-ends-with-an-app)), and mails the person.
Until the next login enrols a new app, the password alone opens enrolment, so sign in soon.

**No key opens the authenticator** (its key left `FIELD_ENCRYPTION_KEYS`): the app and the recovery codes are
two rows, and a right code for the readable one signs in. Any other code is refused as when the cache is down
(`503 staff_login_unavailable`), counts as a try, and logs an ERROR naming the row. See
[secret encryption](secret-encryption.md), "When no key opens one".

## Changing your own second factor

"Two-step verification" in the account menu of both admin sites (`StaffMfaMixin`) shows when the app was
connected and how many recovery codes are left (a warning at `FEW_RECOVERY_CODES`, 3, or fewer). Both changes
use the sign-in's helpers, time limit, failure count and templates, and keep the proof in the session
(`CHANGE_SESSION_KEY`).

| Change | Proof asked | Then |
|---|---|---|
| Another app | an app code or a recovery code (`verify_second_factor`) | enrolment. The old app and codes are deleted in the transaction that stores the new ones, after the new app's first code is right. Leaving earlier changes nothing, except that a recovery code used as proof is spent (the page says so first) |
| New recovery codes | an app code only (`verify_app_code`) | a second step makes them. A recovery code cannot buy ten more, or they would never run out |

- Tries at a new app's first code have their own count, here and at sign-in: 10 a minute
  (`MAX_SETUP_TRIES`, `SETUP_WINDOW_SECONDS`). The page shows that secret, so there is nothing to guess.
- The proof is bound to the session (which gets a new key, so an old cookie copy sees neither secret nor
  codes), the account, its session hash and its authenticator row ids. A change replaces rows, spending every
  proof.
- Each POST locks the account row, then the session row (`SessionStore.hold_row`), and saves the session in the
  same transaction, so a second submit shows the same codes and a second browser must prove itself again.
  Every answer to a change is a redirect; a GET never changes the account. `admin/js/staff_login.js` sends each
  form once.
- The session holds only that codes may be shown, never the codes: the page reads them from their row
  (`unused_recovery_codes`), until confirmed, for the time limit at most, and not once replaced.
- The page opens only for a `PlatformStaffBackend` session and reads and writes only `public`, so a shopper with
  the same id is out of reach (`tests_mt/test_staff_mfa_page_on_a_store_host.py`).

## What ends with an app

When an app is connected, replaced or removed, the account's **other sessions, all its staff tokens and the
AI apps the person connected end** (`staff_mfa._end_sign_ins`). The session in use stays. New recovery codes end
nothing.

A session stands for both factors, so one opened with an app that no longer counts stands for nothing. This
matters after a stolen phone, which often had the admin open, and a forgotten open session.

`UserAccount.security_stamp` is part of the hash Django checks every session against, so a new stamp ends
sessions on every host at once. It is empty for customers, and an empty stamp gives Django's own hash.
`staff_mfa` is its only writer (`UserAccount.save` leaves it out, since an older copy would revive ended
sessions).

A new password ends what a sign-in handed out the same way. It is set by the person's page, the reset link or
`manage.py changepassword`, each saving it through `admin.staff_access.saving_password`.

| Handed out | Ended by |
|---|---|
| a session on any host; a half-done sign-in or change | the session hash, on the next request |
| a staff token (`PlatformStaffToken`, both scopes) | deleted with the change (`end_tokens`); one being minted waits for the account row (`hold_account`) and is refused after it |
| a page builder ticket (`tickets.StaffSignIn`) | it names the admin session, which must still sign the person in when spent (`builder.staff_session.open_session`) |
| an AI app's access and refresh tokens, and untraded codes | allauth compares the stored session hash on every use; the change also deletes the rows (`user.services.logins.end_agent_access`), because allauth accepts one with no hash |
| a change an AI app proposed and nobody approved | `app_not_connected` (`agent.actions.proposals`) |

What stays is not a sign-in: a share-preview link (until expiry or revoke), a scheduled publish, and a password
reset link after an app change (it signs nobody in, and dies with the password, the next sign-in or its hour).

## The person is told

Every change mails the account (`platform.staff_mfa_changed`, `tenant.tasks.send_staff_mfa_changed_email`): an app
connected (the first included), replaced or removed, and new recovery codes. It is in the password reset's
language, says when and in which store's admin, and what to do if it was not them. It names no code, secret or
address. A removal at a terminal speaks for the first open store the person is staff of, or the platform. It is
queued after the commit, so a mail failure undoes nothing.

The change is also logged ("Staff second factor changed", `admin.staff_mfa`, with user id and kind), not in
`django_admin_log`, which is a per-store table where the id may be a shopper's.

## Attempt limits

allauth limits only `/_allauth/`, so `tenant.staff_login_limits` counts the admin login and the token endpoint.
Both reach the password check through `PlatformStaffBackend.authenticate_staff`, which counts.

**Counted first:** `register_attempt` adds one (one Redis script) before the password is looked at, and raises
`StaffLoginLocked` over a budget without checking it.

| Budget (setting, default) | What it bounds |
|---|---|
| account + proven address (`MAX_FAILURES_PER_ACCOUNT_ADDRESS`, 5) | the strict one. It refuses only that address, so knowing a staff email cannot lock the owner out from their own |
| account (`MAX_FAILURES_PER_ACCOUNT`, 50) | guesses spread over many addresses. Past it the account is locked for everyone until the window ends: the remaining denial-of-service bound, which takes 50 attempts over addresses. The only account limit without a proven address |
| proven address (`MAX_FAILURES_PER_IP`, 20) | guesses across accounts. A success gives back only the attempt it counted and never clears it, or one valid login of the attacker's own would reset the run |

- A success clears the account-wide count and that proven address's pair count. A password reset and
  `reset_staff_mfa` clear every count for the account across all addresses.
- The window is `STAFF_LOGIN_WINDOW_SECONDS` (900). The settings are env vars with the `STAFF_LOGIN_` prefix.
  The endpoint's `staff_login` throttle (10 an hour) sits in front.
- An address is proven by the edge's `X-Origin-Verify` (`edge_client_ip`); IPv6 counts on its /64. Without the proof
  (a domain outside our Cloudflare zones, a missing or rotated secret, a direct call to a node) the only address
  known is the proxy peer, shared by everyone behind it, so no address counter applies.
- The account key is the submitted identifier, lower-cased and hashed, whether or not it names an account, so a
  locked unknown address answers like a locked known one.
- A lock refuses even the right password: the form says "Too many failed sign-in attempts. Try again later.",
  the endpoint answers `429 login_locked`. Refused attempts do not extend it.
- The password reset's save (`StaffSetPasswordForm.save`) clears the count **before** saving, so a cache that
  cannot be written fails the reset before anything changes.

## When the cache is down

Staff sign-in is refused on purpose while the counters cannot be read or written (`StaffLoginUnavailable`): the
form says "Sign-in is temporarily unavailable, try again shortly.", the endpoint answers
`503 staff_login_unavailable`, with one ERROR line per attempt and the password never checked. Otherwise an
attacker could lift the limits by overloading Redis. Customer sign-in behaves the same.

The way in during a Redis incident is the cluster. From a `grooveshop-infrastructure` checkout, a command runs
in its own pod (`grooveshop-infrastructure/docs/deploying.md`, "Running `manage.py`"):

```bash
uv run -q scripts/manage-pod.py production changepassword <email>
```

- `changepassword` is our own command in place of Django's: it finds the account in `public`, applies the form's
  password rules and ends the account's sessions, tokens and AI apps. It needs no cache and keeps the
  authenticator.
- `reset_staff_mfa <email>` also clears the attempt counters, so it needs the cache: restore Redis first.

## Forgotten password

The admin login offers "Forgotten your password or username?" on the platform and every store host
(`StaffPasswordResetMixin`). It is **Django's** `PasswordResetView`, not allauth's: allauth's reset belongs to the
shopper account in a tenant schema, while a staff password is on the public row.

- The lookup and the save run in `public`; a store host binds the store's schema, whose rows are shoppers.
- `can_reset_here`: an active staff account with a usable password that could sign in on **this** host: a
  superuser, or on a store host a staff-capable membership there. The platform host serves superusers only. The
  confirm view re-checks.
- **No enumeration.** Every accepted request answers the same. The request does not look the address up: it queues
  `tenant.tasks.send_staff_password_reset_email`. Budgets (`STAFF_PASSWORD_RESET`, per hour): 5 per client address
  (then 429, which says nothing about any address) and 3 per target address (then dropped silently). Both fail
  closed when the cache cannot count.
- The token is Django's: bound to the password hash and `last_login`, it works once and expires after
  `PASSWORD_RESET_TIMEOUT` (an hour). Django swaps it for a session marker on first visit, so it leaks in no
  `Referer`.
- The mail (`platform.staff_password_reset`, [email types](emails/types.md)) is sent by the platform, from
  `"{SITE_NAME}" <DEFAULT_FROM_EMAIL>`, in the store's `default_locale`. Subject and heading name the store; logo and
  footer are the platform's. The link points at the host the request came in on.
- **The second factor is not bypassed.** `post_reset_login` is off and authenticators are untouched. An account
  with no authenticator yet trusts whoever holds the password at first sign-in, so a new member signs in soon
  after being added. The reset also ends the account's tokens and AI apps.
