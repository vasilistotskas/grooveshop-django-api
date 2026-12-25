# Emails: transports, the log, the webhook and the tests

## Transports (`transport.py`, `resend.py`)

`settings.EMAIL_TRANSPORT` (env, `smtp` or `resend`, anything else stops
boot) names the one transport that carries the pipeline's mail.

- **`smtp`** (default; production until the owner switches it, staging
  always): `EmailMultiAlternatives.send()` through the `default` mailer,
  `core.mail.DemoRecipientSuppressingBackend`, which hands the mail to the
  `relay` mailer. Both are in `settings.MAILERS` (Django 6.1); the `relay`
  is built from the same `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`,
  `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`/`EMAIL_USE_SSL`
  and `EMAIL_TIMEOUT` environment variables as before.
  SMTP returns no message id, so `EmailLog.provider_message_id` stays null:
  an environment fact, not a fallback.
- **`resend`**: `POST https://api.resend.com/emails` with `requests`, one
  request per recipient. The body is `from`, `to`, `subject`, `html`,
  `text`, `reply_to` and `headers` (the list headers, `List-Unsubscribe`
  included, only when non-empty) and `attachments` (`filename`, base64
  `content`, `content_type`). `Authorization: Bearer <key>` and
  `Idempotency-Key: <EmailLog.uuid>` (Resend keeps a key for 24 hours).
  The returned `id` is recorded as `provider_message_id`.
  Two hidden **tags**, never headers: `schema=<schema name>` and
  `log=<EmailLog.uuid>`; they come back in the webhook's `data.tags`, which
  is how an event finds its row. No address is in a tag, header or log line.

A demo store's own mailboxes are dropped on both transports
(`core.mail.without_demo_mailboxes`); a message left with no recipient posts
nothing.

A campaign goes out through `POST https://api.resend.com/emails/batch`
(`resend.send_batch`), up to 100 messages of the same shape in one request,
under one key for the batch ([`newsletter.md`](../newsletter.md)).

### Which Resend team

One Resend team per store that has its own verified domain (owner decision
D6); the platform's team carries the platform's own mail and every store
without its own domain.

- The store sends as itself when `emails.sender.own_sender()` is set: its
  `from_email` is set **and** `from_email_verified` is ticked. Then the key
  is `Tenant.resend_api_key` and **only** that: a store with its own domain
  and no key raises `ResendNotConfigured` (an `ImproperlyConfigured`, not a
  class a task retries; the row is `FAILED`) instead of borrowing the
  platform's, whose team does not own the domain.
- Any other store, and every platform type (sent under `public`), uses
  `settings.RESEND_API_KEY`. Empty raises `ResendNotConfigured`.
- `Tenant.resend_api_key` and `Tenant.resend_webhook_secret` are
  Fernet-encrypted (see `secret-encryption.md`), editable by platform staff
  only (the "Email & Security" tab of the platform's tenant admin); a store
  role sees "set / not set". The webhook secret is read by the webhook
  receiver (see The Resend webhook).
- `RESEND_API_KEY` is required in production **and staging** when
  `EMAIL_TRANSPORT=resend`; the `EMAIL_HOST_PASSWORD` environment variable
  is required only for `smtp`. The `EMAIL_TIMEOUT` environment variable
  (`settings.EMAIL_SEND_TIMEOUT`) bounds both the SMTP socket and the
  Resend request.

### Guarding the switch (`src/emails/setup.py`, `src/emails/checks.py`)

A store that sends from its own verified domain and has no key cannot send
over Resend at all, so selecting `resend` while one exists would fail all its
mail for good. One definition (`setup.lacks_resend_key`, `stores_lacking_resend_key`:
Resend selected, active and not suspended, `from_email` set and verified, no
`resend_api_key`, one query on `public`) feeds three guards:

1. **Deploy guard.** `emails.E001`, a `database` system check, is an error
   naming each store and its domain. `migration_preflight` (step 0 of the
   PreSync hook, and CI) runs the database checks first, so a bad switch
   fails the hook before any pod rolls and the previous release keeps sending
   over SMTP. The web process does not query at boot; settings import only
   checks `RESEND_API_KEY`.
2. **Validation at the source.** `Tenant.clean` refuses a save that leaves a
   verified own-domain store without its key while Resend is selected: both
   ticking From Email verified without a key and clearing the key of a
   verified store (error on `resend_api_key`).
3. **Dashboards.** The platform dashboard (`PlatformAlerts`) lists each such
   store ("Emails can't be sent from <domain> until its Resend key is
   saved") with a link to it; the store's own dashboard (`StoreAlerts`, for
   whoever may change store settings, OWNER and ADMIN) tells the merchant
   that its emails are not being sent and to contact support, since only the
   platform can fix it.

All three are inert while `EMAIL_TRANSPORT=smtp`.

### Failures

Every failure is a `requests` exception, so `core.retry` decides as for any
HTTP call. A timeout, a dropped connection, a 5xx and a 429 are retried by
the calling task (`MAIL_TRANSIENT_ERRORS`); any other 4xx is permanent
(`is_permanent_http_failure`). An `HTTPError`'s text is `Resend answered 422
validation_error`: the status and Resend's error name, never its message
(which can quote the address) or the request. A connection error or a timeout
keeps `requests`' own text, which names the host and URL and never the body.
The key is never logged.

A mail to several recipients tries every one before it raises, the first
failure a mail task retries over the others (`sending.md`).

The idempotency key is the delivery's uuid (see Delivery identity across
retries), so a task retry after a lost response sends the same key and Resend
answers with the first message instead of sending a second one. A marketing mail
rendered again differs by its signed unsubscribe token, and Resend then answers
`409 invalid_idempotent_request`. It keeps a key only with a request it accepted,
so that answer is a sent mail whose id is unknown: the row is `SENT` with no
`provider_message_id`, and its first event brings the id.

## The email log (`EmailLog`, `log.py`)

One row per recipient's delivery, in the schema the mail is sent under: a
store's rows in its schema, a platform type's in `public`. `send_email`
creates it before the transport runs (`QUEUED`), so its `uuid` can travel
with the message (the idempotency key and hidden tag of the Resend
transport), then sets `SENT` (`sent_at`, `provider`, `provider_message_id`;
SMTP returns no id, so it stays null there) or `FAILED` (`error`). A skip is
one row with its status and, for a closed gate, the gate's label in `reason`.

**Delivery identity across retries.** `EmailLog.uuid` is the delivery's identity (`log.delivery_id`). Inside a Celery
task it is derived from the task id plus the type, the recipient hash and the
subject; outside a task it is a fresh uuid4. A caller that attempts a mail to one
recipient again from another task passes its own `ref` to `send_email` instead
(the checkout reminder, whose next attempt is the next hourly run). Every copy of a task carries the
same id: its retries, a message delivered again after a worker was lost, and
the sweep's copy of a publish that also wrote its message
(`tenant.celery.dispatch_on_commit` picks the id, see
`docs/deferred-dispatch.md`). A copy of a send that failed (or whose response
was lost) therefore finds the row the earlier one wrote, moves it back to
`QUEUED` and sends under the same uuid, so one row and, on Resend, one
idempotency key cover the whole chain. A recipient whose row is already `SENT`
is returned as sent without a second send: a task that mails two recipients
and fails on the second does not mail the first again, and a second copy of a
task mails nobody. Two different mails of one type to one recipient in one
task differ in their subject, so they stay two deliveries.

**Copies at the same moment.** The sweep's copy and the message that publish
wrote are delivered together once the broker takes messages again, so two
workers can send the same delivery at once. `log.delivering` reads the row and
the transport sends under a PostgreSQL advisory lock on the delivery id
(`core.db.locks.held_across_calls`): the second copy waits until the first has
the transport's answer, then finds the row `SENT` and sends nothing. The lock is the session's, held outside any
transaction (a transaction open across the send would be ended by
`idle_in_transaction_session_timeout`), so a worker that dies takes it along
and the waiting copy sends instead: at once when its process ends, and within
about a minute when its node is lost without closing the socket (every session
sets TCP keepalives, `DB_TCP_KEEPALIVES_*` in `src/settings/database.py`; the
server's own probes give up on a lost client after about half an hour). Inside a transaction (a task applied
eagerly) it is the transaction's and ends with it. A send outside a task has a
fresh id and takes no lock. A wait that runs out (`statement_timeout`, or a
`lock_timeout` a session sets) raises
`OperationalError`, which the mail tasks retry; a database that cannot be
reached at all does not stop the send, as for the row below.
`tests/integration/emails/test_delivery_copies_at_once.py` runs two copies on
two connections.

What a row holds: type key, status, language, the subject that went out, a
keyed hash of the address (`optout.address_hash`) and a masked form
(`j***@e***.com`). **It holds no address and no body**: a body is
re-rendered from the type and its object, and `error` is the failure's class
and SMTP or HTTP code, never its message (a relay's text can quote the
recipient). The warning `Email <type> failed: <class and code>` that
`send.deliver_to` logs carries the same text and no traceback.
The error itself holds no address either, so neither does the task's
failure log (`MonitoredTask.on_failure`), its stored failure row
(`django_celery_results`) or a caller's own log line: the SMTP transport
raises a failure again as the same `smtplib` class with its codes kept (the
retry rules in `core.retry` read them), refused recipients and senders
masked, and the server's reply dropped; any other `smtplib` error keeps its
class with the class name as its text, since the library writes a reply into
some of those too (`transport._without_addresses`). Django's SMTP backend
refuses an address or header value it cannot encode (`"a\x01b"@example.com`
passes `validate_email`) with a `ValueError` that can quote it;
`_deliver_smtp` raises that again as "The mail backend refused the message"
without the text.
`tests/integration/emails/test_email_log.py` scans every column, every
captured log record of a failed SMTP and Resend send, and a task's stored
failure row.
**The log never stops or changes a send.** A write that fails (the insert
before the send, the update after it, a skip) is reported as `Email <type> is
not logged` and swallowed: raising would keep an alert about a failing
database from going out, and would make the task retry, and so send twice, a
mail that has already left. The send then simply has no row.

`EmailEvent` (the provider timeline of one row, unique on the provider's
event id) and `EmailSuppression` (an address hash with a reason and a scope,
kept until removed) are filled by the webhook (next section).

## The Resend webhook (`webhooks.py`, `events.py`, `suppression.py`)

`POST /resend/webhook/`, mounted on **every** host (root-shared, like the Viva
and BoxNow receivers), because each Resend team registers the host that owns
its keys:

- a store with its own team registers its own API host and the delivery is
  verified with that store's `Tenant.resend_webhook_secret`, resolved by the
  host it arrived on;
- the platform's team registers the platform host, verified with
  `settings.RESEND_WEBHOOK_SECRET`; its events are routed by their signed
  `schema` tag to the store (or `public`) that sent the mail.

There is no fallback between the two secrets, and a host with none answers
503 (Resend retries until it is set).

1. **Verification** (`webhooks.verify_signature`): the **Standard Webhooks**
   library's `Webhook(secret).verify` (the `standardwebhooks` package, the
   reference verifier Svix maintains and the `svix` client itself delegates to;
   it has no dependencies of its own). Resend signs with Svix, whose three
   headers are `svix-id`, `svix-timestamp` and `svix-signature`; the adapter
   renames them to the `webhook-` names the library reads. The library checks
   HMAC-SHA256 over `"{id}.{timestamp}.{raw body}"` under the secret (`whsec_` +
   base64), accepts any one of the `v1,` signatures in the header (several while
   a secret rotates), compares in constant time, and refuses a timestamp more than
   five minutes either way, which is the replay guard (fixed by the library, so
   there is no setting). Everything it can raise for a request that is not a
   delivery (a missing header, a malformed signature or secret, a body that is not
   UTF-8) becomes one `InvalidSignature`, so a forged request is a 400, never a
   500. The adapter is pinned by `tests/unit/emails/test_webhook_signature.py`
   against a signature made by the `svix` package itself. The body is verified
   before it is parsed, and capped at `RESEND_WEBHOOK_MAX_BODY_BYTES` (413). 400
   for anything else, with no payload in the log.
2. **Queue.** The view answers 200 at once and queues
   `emails.tasks.process_provider_event(svix_id, payload)`, which runs in the
   schema of the host that received it. `payload` is `events.queued_form` of
   the event, only what the steps below read: its type and time,
   `data.email_id`, the `schema` and `log` tags and the detail tokens. The
   recipients, the sender, the subject and the provider's bounce message,
   any of which can hold an address, are not queued: a task's arguments
   reach its failure log (`MonitoredTask.on_failure`) and its stored result
   (`CELERY_RESULT_EXTENDED`). What is queued is checked to have its shape,
   so no value of another shape (an address where an id belongs) is queued
   either: the type must be one about a message we sent
   (`events.MESSAGE_EVENTS`: not `email.received` or an account event), the
   time must name a real moment with a zone (no bare date or zoneless time), `data.email_id` and the `log` tag must be
   uuids and the `schema` tag a schema name in the characters a Resend tag
   holds. Any other event, a malformed one included, is answered 200 and
   dropped, since a retry would bring the same.
3. **Routing** (`events.route`): a store's endpoint speaks only for that
   store (a tag naming another schema is dropped), the platform's routes by
   the tag to `public` or an existing store, an unknown store is dropped with
   a warning.
4. **Matching** (`events.process`): the row must match BOTH the `log` tag
   (the row's uuid) and `data.email_id` (the provider's id), so a valid event
   can never update another row. A `SENT` row without a provider id (its answer
   was lost, see above) is matched by the tag and takes the id, with the
   provider and the event's time as `sent_at` where it has none, and so is a
   `QUEUED` one whose type says that a request with it may have arrived
   (`EmailType.may_have_left`: a campaign's batch). Any other row not there yet (a fast event can beat
   the send's write of the id) retries up to four times with backoff, then
   ends as a recorded task failure.
5. **Dedupe:** `EmailEvent.provider_event_id` is the `svix-id`, unique per
   schema; a repeated delivery is recorded once and changes nothing. The
   record and the effect below commit in one transaction, taken under the
   address's lock (`suppression.lock`) before any row is written, so a lock
   wait that runs out (a transient database error the task retries) leaves
   neither, and the retry applies the event in full.
6. **Effect:**

| Event | Row status | Also |
|---|---|---|
| `email.sent` | unchanged | recorded |
| `email.delivered` | `delivered` | |
| `email.delivery_delayed` | `delayed` | |
| `email.bounced`, type `Permanent` | `bounced` | `EmailSuppression` (hard bounce, scope all) |
| `email.bounced`, any other type | `delayed` | |
| `email.complained` | `complained` | `EmailSuppression` (complaint, scope marketing, D7) and an `EmailOptOut` for every marketing type |
| `email.failed` | `failed` | the reason token in `error` |
| `email.suppressed` | `provider_suppressed` | `EmailSuppression` (provider, scope all) |
| `suppression.removed` | (no row: the event is about an address) | the endpoint team's holds of that address made before it are deleted (see Store inboxes on the suppression list) |

   A permanent bounce, a provider-suppressed address, a failed mail and a
   complaint are also handed to the mail's type (`EmailType.on_refusal`), in the same transaction:
   a campaign ends the subscription it was sent for on a bounce or a complaint
   (`newsletter.outcomes`), and a gift card is not delivered after all on any of
   the first three (`giftcard.delivery`).

   The status only moves forward (`events.RANK`: sent, delayed, delivered,
   failed, bounced or suppressed, complained), because events arrive out of
   order. `detail` keeps the bounce type and sub-type, the failure reason or
   the suppression type as fixed tokens, never an address or the provider's
   message. Open and click events are not subscribed (D9); one that arrives is
   recorded and changes nothing.

**Suppression at send time.** `send_email` asks `suppression.blocking` before
it renders: `all` blocks every type, `marketing` only a marketing one. A
blocked recipient is a `skipped_suppressed` row and `Delivery`. A required
mail (a receipt, a security code) to an `all`-suppressed address is not sent
either, and is logged at WARNING so it is never lost silently. An address
can have several holds (below): it is blocked while any hold whose scope
covers the type is there.

**Whose hold a row is** (`suppression.suppress`, `models.EmailSuppression`).
A row is one hold, and an address can have several, each lifted on its own:
one per Resend team and scope (unique on hash, `team` and `scope`). A row
written from an event mirrors a hold on a Resend team's suppression list:
`team` is the team whose endpoint verified the event
(`events.endpoint_team`: the platform's endpoint speaks for the platform's
team, a store's own endpoint for that store's team), and `held_since` the
time of that team's latest event of that scope, by Resend's clock. A newer
event of the same team and scope moves the hold to itself (its time, reason
and source log); an older one leaves it. A complaint and a bounce are two
holds, so a removal between them lifts the older one only, in whatever order
the three arrive, and one team's removal never lifts another team's hold. A
row written when a store's test was refused (below) is held by no provider
(`EmailSuppression.Team.NONE`), the platform's alone: no removal at Resend
lifts it and no event takes it, only a deletion in the store's admin. A row
written before holds had teams has no team (`""`, unknown) and keeps only
when it was written (`created_at`; `held_since` is empty). It came from
Resend, so a removal there by either team lifts it when the row is older
than the removal (`events._clear`): the operators' notice tells them to
remove the address on either team's suppressions page
(`tenant.emails._team_label`), and the store's warning goes. A team that
still holds the address reports it again on the next send, which writes
that team's hold: one dropped message, then the right state. When an event
comes first, the next suppression event of a team about the address of the
row's scope makes the row that team's hold, with its time, reason and source
log, instead of writing a second row (`suppression.hold`), so that team's
removal lifts it; taking a row for every email reports nothing, since it
blocked the alerts before. An event of another scope writes a hold of its
own beside the row: a marketing event leaves a row for every email as it is,
and an event for every email over a marketing row is a new hold, dated from
its own `created_at` (the alerts stop now, not when the marketing row was
written), reported as any new hold; the marketing row stays until a removal
lifts it.
When a team removes the address, the removal's time is kept as an
`EmailSuppressionRemoval` (the platform team's in `public`, a store's own
team's in that store), and a suppression event of that team older than it,
delivered late, writes nothing. Every writer of an address's rows (an event,
a removal, a refused test, an admin deletion: a bulk one takes every selected
address's lock in hash order) holds one advisory lock on its hash
(`suppression.lock`, `core.db.locks.held_across_calls`), the same key in
every schema, so none reads a row another is changing.

**Nothing here removes an address from Resend's list.** The sending keys
are restricted to sending, and Resend refuses them anything else (`401
restricted_api_key`), so no full-access key is kept anywhere and nothing
calls `DELETE /suppressions`
(https://resend.com/docs/dashboard/api-keys/permissions). Every Resend team
a store sends through is the platform's operators': the platform's own, or
the team of a store's own sending key (`resend.api_key`). Each team has its
own suppression list, and the dashboard's suppressions page
(`resend.DASHBOARD_SUPPRESSIONS_URL`,
https://resend.com/docs/dashboard/emails/email-suppressions) shows the team
chosen in its team switcher, so the operators choose each team that holds
the address, as their notice names it (`tenant.emails._team_label`), and
remove it there. Resend then sends `suppression.removed` to that team's
endpoint, which deletes that team's holds (below).

### Store inboxes on the suppression list (`inboxes.py`, `inbox_check.py`, `emails.py`)

A store's alerts to its staff (`EmailType.to_store_inboxes`, every
`staff_email` type: `team.*`, `ops.*`) go to the addresses its `Tenant` row
names (`recipients.STORE_INBOX_FIELDS`: `contact_email`, `owner_email`). When
one of them is suppressed for every email, its alerts are skipped as for any
address (the provider would drop them, and writing to a dead mailbox again
hurts the shared sending domain). A per-store allow-list that bypassed the
list would not help: Resend's list covers the whole team and drops the mail
on its side. What differs is that the store and the platform are told.
Whether a row is an inbox's is decided by the address (its hash against the
store's current inbox addresses), not by the mail that bounced, and only for
rows of scope `all` in a store's schema: a complaint (marketing) blocks no
alert, and the platform's `public` rows have no store to tell, even where
the platform's own `Tenant` row is bound (a request to the platform's host:
its addresses are no store's inboxes).

- **The platform operators' email.** When a hold for every email is written
  on such an address (`suppression.hold`, from `email.bounced` Permanent,
  `email.suppressed` or a refused test), `inboxes.report_new_hold` queues
  `emails.tasks.tell_platform_inbox_suppressed` with the inbox's hash, once
  per new hold (a renewed hold and a skip queue nothing). The task runs in
  the store's schema and reads the holds again (lifted, a marketing hold
  only, or the store changed its address: nothing is sent), then sends
  `platform.store_inbox_suppressed` from `public` to `settings.ADMINS`, in
  the platform's language; `send_email` tries every operator before it
  raises (`sending.md`), so a refused mailbox does not keep the notice from
  the others, and the retry of a transient failure sends it only to those
  not sent yet. It names the store, the masked address, the
  setting, the reason, the date of the oldest hold and every team that
  holds the address (`_team_label`: the platform's team, or the team of
  the store's own sending key), and links to the store's page in the
  platform admin, to the hold in the store's admin and to Resend's
  suppressions page, which opens on the team chosen in the dashboard. No
  link carries the address.
- **The owners' email.** On the same new hold, and on every skip of an inbox
  alert because of one (`send_email`), `inboxes.report` queues
  `emails.tasks.tell_owners_inbox_suppressed` with the inbox's hash, unless
  every current owner was told about that inbox within
  `EMAIL_INBOX_NOTICE_INTERVAL_HOURS` (env, default 24): a new owner, or one
  an earlier task did not reach, is still due. The task holds an advisory
  lock on the inbox (`core.db.locks.held_across_calls`), so tasks queued by
  two skips, and a task's retries, run one after the other, and reads the
  inbox's holds again (lifted, or the store changed its address: nothing is
  sent). It then sends `team.inbox_suppressed` to each of the store's active
  OWNER memberships on its own, at their own account addresses (read in
  `public`, where the platform's accounts are), skipping an owner told about
  this inbox within the interval: a failure for one owner is logged on that
  owner's row and the others are still told. Each owner's outcome is kept in
  `EmailInboxNotice` (inbox hash, owner hash, time) as soon as it is final:
  sent, skipped, or refused for good (`core.retry.is_permanent_failure`),
  which another attempt inside the interval would not change. A refusal of the
  sending credentials (`is_sending_credentials_refused`) is not the owner's and
  marks nobody. A transient failure is left unmarked and raised after the other owners are tried, so
  the retry sends it to that owner alone, and a worker stopped mid-run
  leaves the rest due for the next event or skip. The marks belong to the
  inbox, not to a hold: a removal, a refused test or another team's hold
  does not tell an owner again inside the interval. One the store has
  suppressed (the inbox itself, when it is also an owner's account address)
  is skipped and logged by `send_email` like any suppressed address, and a
  store with nobody to tell logs a `skipped_no_recipient` row and marks
  nobody. It names the masked address, the setting, the reason, the date and
  the alerts skipped since, says that the platform has been told and
  unblocks the address, and has no button: the store cannot lift a hold.
- **The admin.** The store dashboard (`StoreAlerts`, for whoever may view the
  suppression list) and the store profile (`TenantAdmin`, above the tabs, on
  the store's own admin) show one alert per suppressed inbox, built once in
  `admin.dashboard.alert.inbox_alerts`: the address, the setting, the alerts
  skipped since, and that the platform has been told. The suppression list
  shows which setting names the address. A row held by no provider is
  removed by deleting it there, under the address's lock.
- **The send test** (`tenant.admin.inbox_test.InboxTestMixin.send_inbox_test`,
  a detail action of the store profile, for whoever may change it, offered
  while one of its inboxes has no hold for every email: `inboxes.unheld`).
  It spends one test of the staff member's `EMAIL_TEST_SENDS_PER_HOUR`
  (`testsend.spend`) and sends `team.inbox_check` to each such inbox
  through the transport its alerts use (`inbox_check.send`: `deliver_to`
  with `test_by`, so `is_test` and `triggered_by_staff` on its log row
  record who sent it, and with the row's own uuid as `ref`, so the test
  reads its own row afterwards and never another staff member's test of
  the same address at the same time). An inbox held meanwhile is not sent
  to. If the
  address bounces later, the provider's event suppresses it as any bounce
  does. If the mail server refuses the address itself for good at once
  (`core.retry.is_recipient_refused`: an SMTP 5xx for the recipient), no
  event follows, so the hold is written there, for every email and held by
  no provider (`EmailSuppression.Team.NONE`, the platform's alone;
  `suppression.hold`, as an event writes it), from that test's own failed
  row, and the store and the platform are told as for any new hold. A refusal of our own
  credentials (`core.retry.is_sending_credentials_refused`: SMTP
  authentication, an HTTP 401 or 403) or a provider that is not set up is
  reported as the platform's sending setup and holds nothing, and so does
  any other failure: Resend's errors are about the request, never the
  recipient, since it accepts a suppressed address and reports it by event
  (https://resend.com/docs/api-reference/errors).
- **`suppression.removed`** (`events.removed`): an address the operators
  took off Resend's list lifts the holds of the team whose endpoint verified
  it (`events.endpoint_team`), fixed when the event was received, never
  worked out again from which stores send through that team now. The
  receiver queues it as `emails.tasks.apply_suppression_removal` with the
  address's hash and the event's time (`events.removal_of`), never the
  address, since a task's arguments reach its failure log and stored row;
  the task runs in the receiving host's schema, which names the team. The
  event has no tags. On a store's own endpoint it deletes that store's
  own-team rows; on the platform's endpoint the platform team's rows in
  `public` and in every store (`suppression.every_schema`), a store that has
  its own sender now included, since its rows from before were the platform
  team's. Only rows held since before the event's `created_at` are deleted,
  so a late or retried delivery cannot undo a hold that is newer, and the
  removal's time is kept (`suppression.record_removal`). It runs under the
  address's lock. The removal's time and each schema are written in their
  own savepoints: a database error in one is logged (schema and error class,
  never the address) and the others are still written, then
  `events.RemovalIncomplete` makes the task retry it (everything written
  again, `max_retries` 4), and a schema that keeps failing ends as a
  recorded task failure. An event whose `data` is not an object, without an
  address, or without a real time with its zone is dropped. Every endpoint
  must be subscribed to it.

A shopper's address keeps the strict behaviour: skipped, logged, nobody told.

**Retention.** `EMAIL_LOG_RETENTION_DAYS` (store setting, default 90, `0`
keeps everything, validator `emails.log.validate_retention_days_setting`).
`emails.tasks.purge_expired_email_logs` deletes through
`core.retention.delete_in_batches`, in public from beat and per store through
`tenant.tasks.fanout_purge_expired_email_logs` (`include_suspended=True`);
events cascade; suppressions, removal times and the owners' notice marks
stay. The `email-log` block of a privacy policy (`src/page_config/legal_disclosures.py`,
`src/core/templates/legal/email_log.html`) states the store's own number of
days and what a row holds about the recipient, and the policy's purposes say why
the log is kept (`PRIVACY_EMAIL_LOG_PURPOSE`, `src/page_config/legal_texts.py`),
and that a suppression, then the hash and time of its removal, outlive it. So a
field added to one of these tables about them, a new use of it or another
retention changes that text too. Staging anonymisation deletes every one of
these tables, the opt-outs included (`src/devtools/anonymise/rules.py`).

## Not built yet

- A deferred (`defer`) send; there is no `X-Entity-Ref-ID`.
- The order note that tells staff a receipt was not sent because the address
  is suppressed (it needs a hook on `EmailType` the order types implement).
- "Edit the wording" on an email's page (Step 4). A real object is chosen only
  for the order types, every other type previews its `sample`.

## Tests

- `tests/unit/emails/`, `tests/integration/emails/`, `tests_mt/test_email_isolation.py`:
  the registry, gates, switch, opt-out, headers, header safety and the
  per-schema isolation. The contract is proven over probe types
  (`tests/utils/emails.py`): the `catalogue` fixture swaps the registry's
  contents for the test and restores them. Never register a probe type in
  production code. A test that runs a store email (an order task) needs a
  store bound: `tests.utils.staff.store_tenant` + `bind_store_tenant`.
- `tests/integration/emails/test_send_each_recipient.py`: a store staff mail
  to a contact and an owner address tries both before it raises (a refusal,
  a transient failure and its retry sending only to the one not sent, the
  transient raised over a refusal and over a `ValueError`), and one
  recipient's failure is raised as it was.
- `tests/unit/emails/test_webhook_signature.py`, `tests/integration/emails/test_resend_webhook.py`
  and `tests_mt/test_email_webhook_routing.py`: the queued form (an event not ours or of another shape dropped, no address
  in the arguments, the failure log or the stored result), verification (changed byte,
  stale timestamp, other secret, no fallback between the two secrets, 503,
  413), every event's effect, the forward-only status, dedupe, matching on
  both ids, suppression scopes, `send_email` honouring the list, and the
  cross-schema isolation with real schemas.
- `tests/integration/emails/test_resend_setup_guard.py`: who is lacking a key
  (one query), the system check and `migration_preflight` failing, the
  `Tenant.clean` refusal, both dashboards and their roles.
- `tests/integration/emails/store_inboxes/` (shared helpers in
  `tests/utils/store_inboxes.py`): which types go to the
  inboxes, the owners' notice (each event that writes the row, the widening,
  the interval and the task it does not queue, a suppressed owner address
  skipped, each owner told on their own and marked once final, two tasks
  for one inbox and a transient failure's retry telling each owner once),
  the dashboard and store-profile alerts, the platform operators' notice
  (sent once per new hold, its links and no address in it, every team
  named, nobody told for a skip, a complaint or a shopper, the task reading
  the holds again, each operator tried and a transient failure's retry
  telling that operator alone), the send test (offered only while an address is
  unheld, STAFF refused, the allowance, a refused address held and everyone
  told, failures not about the address holding nothing),
  `suppression.removed` (only the endpoint team's older holds, a late older
  event writing nothing, a newer hold surviving a delayed removal, each
  team's hold of each scope apart, a complaint and a bounce around a
  removal in any order, malformed events dropped) and the address's lock
  taken by each writer (an event that waits too long applied by its retry,
  the admin's single and bulk deletions, the latter in hash order).
  `tests_mt/test_email_webhook_routing.py` proves the team each endpoint
  records and that a removal reaches only its team's rows, in every schema.
- `tests/integration/emails/test_resend_transport.py`: the request (key,
  idempotency key, tags, attachments, headers), which key a store uses, the
  retry verdict of each failure, demo suppression. HTTP is mocked at
  `requests.post`.
- `tests/integration/emails/test_email_log.py`: a row for every outcome, no
  raw address in any column, a failure never reaches the row, the retention
  sweep. `tests_mt/test_email_isolation.py` proves a platform type's row is in
  `public` and a store's in its own schema.
- `tests/integration/emails/test_golden_render.py` records every order
  email as it is sent today (subject, recipients, From, Reply-To, headers,
  attachment names, HTML and text, in Greek and English) under
  `tests/integration/emails/golden/`. A send site that moves onto the
  pipeline must keep these equal; a deliberate change re-records them in the
  same commit (`GOLDEN_UPDATE=1 uv run pytest <test>`, helper
  `tests/utils/golden.py`). Everything a body prints is pinned; the only
  normalised value is the footer's copyright year. The Greek files need
  the compiled catalogue (`manage.py compilemessages --ignore=.venv`); the
  test fails with that instruction rather than recording English.
- `tests/integration/emails/test_golden_render_domains.py` does the same
  for the product, gift card, B2B, contact, account and cart emails. It
  pins what the rows cannot (the user and product ids, the signer's clock,
  `SECRET_KEY`, `EMAIL_HASH_KEY`) because the factories draw at random.
- `tests/unit/emails/test_only_transport_sends.py` reads every module's
  syntax tree and fails when a module outside `src/emails/transport.py` imports or
  calls `EmailMessage`, `EmailMultiAlternatives`, `send_mail`,
  `send_mass_mail`, `mail_admins` or `mail_managers`: a send site that skips
  the pipeline skips the switch, the opt-out and the headers.
- `tests/integration/emails/test_golden_render_platform.py` records the
  platform's mail. The billing notices and the staff reset were recorded on
  the old send paths and kept equal, but for the deliberate differences (a
  named `From`, the platform's brand on the staff reset); the operator mail
  had no template, so its files record what it is now. It pins the platform
  name, sender, contact address and static host so the files do not follow
  `.env`.
- `tests/integration/emails/test_golden_render_allauth.py` records the
  20 allauth mails through the adapter, and fails for a type with no
  case. `tests/integration/user/test_allauth_flows_use_the_pipeline.py`
  drives the real headless endpoints (sign-up, password reset, login
  code), and `test_allauth_email_store_identity.py` discovers the kinds
  from the installed allauth and fails for one that is not mapped.
- `tests/integration/emails/test_golden_render_ops.py` records the
  operational alerts through the real code that sends them. They had no
  template and no translation before, so the files record what they are now.
- `tests_mt/test_platform_email_pages.py`: the control plane's page with real
  schemas (only the platform's emails, the `public` figures, log and suppression
  list, no orders, Send test to the operator and logged in `public`, throttle,
  no toggle, the dashboard alert, the sidebar entry, cached figures never shared
  across schemas).
- `tests/integration/emails/test_email_pages.py`: the status page (tabs,
  search, state filter, figures against a hand-computed fixture, flat queries),
  one email's page, the Send test (only the signed-in account, throttle,
  marked as a test), the log (masked, exact-address search, filters, read-only),
  the suppression list and its removal, and the dashboard count.
- `tests/integration/emails/test_switch_admin.py`: the page's permissions
  (ADMIN and OWNER switch, STAFF only look), toggling changes
  what `send_email` does, history, the cache generation, and a required or
  unknown type refused.
- `tests/integration/emails/test_ops_alerts.py`: each real sender honours
  its switch and keeps its bookkeeping, a store with nobody to write to skips
  the mail, and carrier code imports no `send_mail`.
  `test_import_ops_alert_switches.py` runs `emails/0003` over the settings a
  store is in.
- `tests/integration/emails/test_every_type.py` is parametrised over
  `registry.all_types()`, so a type added to any `src/<app>/emails.py` is covered
  without editing a test: its sample sends, a closed gate stops it with the
  gate's label, a store's switch stops a switchable one and refuses a
  required one, the headers are exactly those of its audience and kind, an
  opt-out stops marketing mail and only that, and the preview is the mail
  sent.
- `tests/integration/emails/test_domain_tasks.py`: what each migrated task
  does with a skip (alerts stay armed, claims are released or settled).
- Add a golden case (the helper takes any sent message) before moving
  another domain's send sites onto the pipeline. A test about what an email
  says rather than whether it is sent uses the `open_email_gates` fixture.
