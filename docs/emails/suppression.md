# Emails: the suppression list and the store's inboxes

This page says which addresses are not written to, how a hold is lifted, and what happens when a
store's own alert address is held. Read it before changing `suppression.py`, `inboxes.py` or the send
test. The webhook that writes holds is in [`delivery.md`](delivery.md).

| File | What it does |
|---|---|
| `src/emails/suppression.py` | Holds, removals and the address lock |
| `src/emails/events.py` | Applies `suppression.removed` |
| `src/emails/inboxes.py`, `src/emails/inbox_check.py` | The store's inboxes, their notices and the send test |
| `src/emails/emails.py`, `src/tenant/emails.py` | The notices |

## At send time

`send_email` asks `suppression.blocking` before rendering. A hold of scope `all` blocks every type, and
`marketing` only a marketing one. A blocked recipient is a `skipped_suppressed` row. A required mail
(receipt, security code) to an `all`-held address is not sent either and is logged at WARNING, so it is
never lost silently. An address is blocked while any hold covering the type exists. A shopper's address is
skipped and logged, and nobody is told.

## Whose hold a row is

An address can have several holds, one per Resend team and scope (unique on hash, `team`, `scope`), each
lifted on its own.

- A row from an event mirrors a hold on a team's list. `team` is the team whose endpoint verified the event
  (`events.endpoint_team`), and `held_since` the time of its latest event of that scope, by Resend's clock.
  A newer event moves the hold to itself; an older one leaves it.
- A complaint and a bounce are two holds, so a removal between them lifts only the older one, and one
  team's removal never lifts another's.
- A hold written when a store's send test is refused has no provider (`Team.NONE`). Only a deletion in the
  store's admin lifts it.
- A row with no team (`""`) is lifted by a removal of either team that is newer than it, so the operators'
  notice says to remove the address on either team's page. A team that still holds it reports it again on
  the next send: one dropped message, then the right state.
- The first event of a team about the address, in the same scope, makes a teamless row that team's
  (`suppression.hold`) and reports nothing new. An event of another scope writes its own hold beside it,
  and a new `all` hold is reported.
- A removal is kept as an `EmailSuppressionRemoval` (the platform team's in `public`, a store team's in the
  store), so a late event older than it writes nothing.
- Every writer of an address's rows (event, removal, refused test, admin deletion) holds one advisory lock
  on its hash (`suppression.lock`), the same in every schema. A bulk deletion takes every selected lock in
  hash order.

## Lifting a hold

**Nothing here removes an address from Resend's list.** The sending keys are restricted to sending
([Resend's key permissions](https://resend.com/docs/dashboard/api-keys/permissions)), so no full-access key
is kept. Every team belongs to the platform's operators. To unblock:

1. Open the team's suppressions page
   ([dashboard](https://resend.com/docs/dashboard/emails/email-suppressions),
   `resend.DASHBOARD_SUPPRESSIONS_URL`).
2. Choose each team that holds the address in the team switcher, as the operators' notice names it.
3. Remove the address. Resend sends `suppression.removed` to that team's endpoint, which deletes that
   team's holds.

A new consent does not lift a suppression. Every endpoint must subscribe to `suppression.removed`.

### How `suppression.removed` is applied

- The receiver queues `apply_suppression_removal` with the address's hash and the event's time, never the
  address.
- A store's endpoint deletes that store's own-team rows. The platform's deletes the platform team's rows
  in `public` and every store, including one that now has its own sender.
- The team is fixed when the event is received (`events.endpoint_team`), not worked out again.
- Only rows held before the event's `created_at` are deleted, so a late delivery cannot undo a newer hold.
- Each schema is written in its own savepoint. A schema that fails is logged, the others are written, and
  the task retries up to 4 times, then ends as a recorded task failure. An event without an object `data`, an address or a zoned time is
  dropped.

## The store's own inboxes

A store's alerts (every `staff_email` type: `team.*`, `ops.*`) go to the addresses its `Tenant` row names
(`STORE_INBOX_FIELDS`: `contact_email`, `owner_email`). A held inbox is skipped like any address, but the
store is losing its own alerts, so the store and the platform are told.

- An inbox is decided by the address (its hash against the current inbox addresses), not the mail that
  bounced.
- Only `all` holds in a store's schema count. A complaint blocks no alert, and the platform's `public` rows
  have no store to tell.
- A per-store allow-list would not help: Resend's list covers the whole team and drops the mail itself.

### The operators' email

A new `all` hold on an inbox (bounce, provider suppression or refused test) queues
`tell_platform_inbox_suppressed` once. A renewed hold or a skip queues nothing. The task re-reads the
holds in the store's schema and sends nothing if they are lifted, marketing only, or the address changed.
Else it sends `platform.store_inbox_suppressed` to `ADMINS` from `public`, in the platform's language.

It names the store, masked address, setting, reason, the oldest hold's date and every team holding the
address, with links to the store in the platform admin, the hold in the store admin and Resend's page. No
link carries the address.

### The owners' email

On the same new hold, and on every skipped inbox alert, `inboxes.report` queues
`tell_owners_inbox_suppressed`, unless every current owner was told about that inbox within
`EMAIL_INBOX_NOTICE_INTERVAL_HOURS` (24).

- The task holds an advisory lock on the inbox, so copies run one after the other, and re-reads the holds.
- It sends `team.inbox_suppressed` to each active `OWNER` at their own account address, one at a time. A
  failure for one is logged on its row and the others are still told.
- Each final outcome is kept in `EmailInboxNotice` (inbox hash, owner hash, time): sent, skipped or refused
  for good. A refusal of the sending credentials marks nobody. A transient failure is left unmarked and
  retried for that owner alone.
- A worker stopped mid-run leaves the rest due for the next event or skip.
- The marks belong to the inbox, so a removal or another team's hold does not tell an owner again within
  the interval. A new owner, or one an earlier task did not reach, is still due.
- A suppressed owner address (the inbox itself, say) is skipped and logged. A store with no owner logs a
  `skipped_no_recipient` row.
- It names the masked address, setting, reason, date and alerts skipped since, says the platform has been
  told, and has no button, because the store cannot lift a hold.

### What the admin shows

The store dashboard (`StoreAlerts`, for whoever may view the suppression list) and the store profile show
one alert per suppressed inbox (`admin.dashboard.alert.inbox_alerts`): address, setting, alerts skipped and
that the platform has been told. The suppression list shows which setting names the address.

### The send test

"Send a test to the alert addresses" on the store profile (`InboxTestMixin.send_inbox_test`, for whoever
may change the profile), offered while an inbox has no `all` hold (`inboxes.unheld`).

- It spends one of the staff member's `EMAIL_TEST_SENDS_PER_HOUR` and sends `team.inbox_check` to each such
  inbox through the alerts' transport, as a test (`is_test`, `triggered_by_staff`). An inbox held meanwhile
  is not sent to.
- A later bounce suppresses it like any bounce.
- An address the mail server refuses at once (SMTP 5xx for the recipient) gets no event, so the hold is
  written here (`all`, `Team.NONE`) and everyone is told.
- A refusal of our credentials (SMTP auth, HTTP 401 or 403) or a provider that is not set up is the
  platform's sending setup and holds nothing. Any other failure holds nothing: Resend's errors are about
  the request, never the recipient
  ([Resend errors](https://resend.com/docs/api-reference/errors)).
