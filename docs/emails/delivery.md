# Emails: transports, the log, the webhook and the tests

This page says how a mail leaves the platform, how each send is logged, what the provider reports
back, and which tests cover it. Read it before changing a transport, the email log, the Resend webhook
or an email test. The suppression list and the store's inboxes are in [`suppression.md`](suppression.md).

## Transports (`transport.py`, `resend.py`)

`EMAIL_TRANSPORT` (env: `smtp` or `resend`, anything else stops boot) names the one transport. Production
uses `resend`. The default, `smtp`, is what staging uses.

| Transport | How it sends | Provider message id |
|---|---|---|
| `smtp` | `EmailMultiAlternatives.send()` through the `default` mailer, `core.mail.DemoRecipientSuppressingBackend`, which hands to the `relay` mailer. Both are in `settings.MAILERS`, built from the `EMAIL_*` variables | None, so `EmailLog.provider_message_id` stays null |
| `resend` | `POST https://api.resend.com/emails` with `requests`, one request per recipient | Returned `id` |

The Resend body is `from`, `to`, `subject`, `html`, `text`, `reply_to`, `headers` and `attachments`, with
`Authorization: Bearer <key>` and `Idempotency-Key: <EmailLog.uuid>` (Resend keeps a key for 24 hours).
Two hidden **tags** carry `schema=<schema>` and `log=<EmailLog.uuid>`, and the webhook returns them, which
is how an event finds its row. No address is ever in a tag, header or log line.

A demo store's own mailboxes are dropped on both transports (`core.mail.without_demo_mailboxes`), and a
message left with no recipient sends nothing. A campaign goes out through
`POST https://api.resend.com/emails/batch`, up to 100 messages under one key
([`newsletter.md`](../newsletter.md)).

### Which Resend team

Each store with its own verified domain has its own Resend team. The platform's team carries the
platform's mail and every store without its own domain.

- A store sends as itself when `sender.own_sender()` is set (`from_email` set **and** `from_email_verified`).
  Then the key is `Tenant.resend_api_key` and **only** that. With no key it raises
  `ResendNotConfigured` (not retried, the row is `FAILED`) instead of borrowing the platform's, whose team
  does not own the domain.
- Every other store and every platform type uses `settings.RESEND_API_KEY`. Empty raises
  `ResendNotConfigured`.
- `Tenant.resend_api_key` and `resend_webhook_secret` are Fernet-encrypted
  ([`secret-encryption.md`](../secret-encryption.md)), editable by platform staff only (the
  "Email & Security" tab). A store role sees "set / not set".
- `RESEND_API_KEY` is required in production and staging with `resend`, and `EMAIL_HOST_PASSWORD` only with
  `smtp`. `EMAIL_TIMEOUT` (`EMAIL_SEND_TIMEOUT`) bounds both the SMTP socket and the Resend request.

### Guarding the switch (`setup.py`, `checks.py`)

A store with its own verified domain and no key cannot send over Resend, so selecting `resend` would fail
all its mail. `setup.lacks_resend_key` and `stores_lacking_resend_key` (active, not suspended stores, one
query on `public`) feed three guards. All are inert while the transport is `smtp`.

1. **Deploy guard.** `emails.E001`, a `database` system check, names each store and domain.
   `migration_preflight` (PreSync step 0, and CI) runs it, so a bad switch fails before any pod rolls
   and the previous release keeps sending.
2. **Validation.** `Tenant.clean` refuses a save that leaves a verified own-domain store without a key
   while Resend is selected.
3. **Dashboards.** The platform dashboard (`PlatformAlerts`) lists each such store with a link. The
   store's own (`StoreAlerts`, `OWNER` and `ADMIN`) says its emails are not being sent and to contact
   support, since only the platform can fix it.

### Failures and retries

A failed request to Resend is a `requests` exception, so `core.retry` decides. A missing key
(`ResendNotConfigured`) is not one and is not retried.

- A timeout, dropped connection, 5xx, 408 or 429 is retried by the calling task. Any other 4xx is
  permanent (`is_permanent_http_failure`).
- An `HTTPError` reads `Resend answered 422 validation_error`: the status and Resend's error name, never its
  message, which can quote the address. A connection error keeps `requests`' text, which names the host
  and URL and never the body. The key is never logged.
- A mail to several recipients tries every one before raising ("Failures and retries" in
  [`sending.md`](sending.md)).
- The idempotency key is the delivery's uuid, so a retry after a lost response gets the first message
  back instead of a second send. A marketing mail rendered again differs by its unsubscribe token, and
  Resend answers `409 invalid_idempotent_request`. It keeps a key only with an accepted request, so the
  row is `SENT` with no message id, and its first event brings the id.

## The email log (`EmailLog`, `log.py`)

One row per recipient's delivery, in the schema the mail is sent under (a store's rows in its schema, a
platform type's in `public`). `send_email` creates it `QUEUED` before the transport runs, so its uuid
travels with the message, then sets `SENT` (`sent_at`, `provider`, `provider_message_id`) or `FAILED`
(`error`). A skip is one row with its status, and the gate's label in `reason` for a closed gate.

### What a row holds

Type key, status, language, the subject, a keyed hash of the address (`optout.address_hash`) and a masked
form (`j***@e***.com`). **No address and no body:** a body is rendered again from the type and its object.

Failures hold no address either:

- `error` is the class and SMTP or HTTP code, never the message, which can quote the recipient. The
  warning `send.deliver_to` logs says the same, with no traceback.
- The SMTP transport re-raises the same `smtplib` class with codes kept (`core.retry` reads them),
  refused recipients and senders masked and server text dropped (`transport._without_addresses`).
- A `ValueError` from Django's backend (`"a\x01b"@example.com` passes `validate_email`) is re-raised as
  "The mail backend refused the message".

`tests/integration/emails/test_email_log.py` scans every column, every log record of a failed send and a
task's stored failure row.

**The log never stops or changes a send.** A failed write is logged as `Email <type> is not logged` and
swallowed. Raising would stop an alert about a failing database from going out, and make a task resend a
mail that has already left. A batch is the exception (`log.claim`): its rows must exist, because a bounce
finds its recipient only through them.

### Delivery identity across retries

`EmailLog.uuid` is the delivery's identity (`log.delivery_id`).

- Inside a Celery task it derives from the task id, type, recipient hash and subject. Outside a task it is
  a fresh uuid. A caller that tries one recipient again from another task passes its own `ref` (the
  checkout reminder, whose next attempt is the next hourly run).
- Every copy of a task has the same id: retries, redelivery after a lost worker, and the sweep's copy of a
  publish that also went out ([`deferred-dispatch.md`](../deferred-dispatch.md)).
- So a copy of a failed send finds the row, moves it to `QUEUED` and sends under the same uuid: one row and
  one Resend key. A row already `SENT` is returned without sending again.
- Two different mails of one type to one recipient in one task differ in subject, so they stay two.

**Copies at the same moment.** Two workers can send the same delivery at once. `log.delivering` holds a
PostgreSQL advisory lock on the delivery id (`core.db.locks.held_across_calls`) while the transport runs, so
the second copy waits and then finds the row `SENT`.

- The lock is the session's, held outside any transaction, which
  `idle_in_transaction_session_timeout` would end. A dead worker releases it, within about a minute if its
  node is lost (TCP keepalives, `DB_TCP_KEEPALIVES_*`).
- A wait that runs out raises `OperationalError`, which mail tasks retry. A database that cannot be reached
  does not stop the send.
- A send outside a task has a fresh id and takes no lock. Inside a transaction (an eager task) the lock is
  the transaction's.

`tests/integration/emails/test_delivery_copies_at_once.py` runs two copies on two connections.

`EmailEvent` (the provider timeline of a row) and `EmailSuppression` are filled by the webhook.

## The Resend webhook (`webhooks.py`, `events.py`)

`POST /resend/webhook/` is mounted on every host, because each Resend team registers the host that owns
its keys:

| Team | Endpoint | Verified with | Events |
|---|---|---|---|
| A store's own | Its API host | `Tenant.resend_webhook_secret` (by host) | That store's only |
| The platform's | The platform host | `RESEND_WEBHOOK_SECRET` | Routed by the signed `schema` tag to the store or `public` |

There is no fallback between the two secrets. A host with none answers `503`, and Resend retries.

1. **Verify** (`webhooks.verify_signature`) with the `standardwebhooks` library, the reference verifier
   Svix maintains. Resend's `svix-*` headers are renamed to `webhook-*`. It checks HMAC-SHA256 over
   `{id}.{timestamp}.{raw body}` and a five-minute timestamp window, the replay guard. Anything that is not
   a valid delivery is a `400`. The body is capped at `RESEND_WEBHOOK_MAX_BODY_BYTES` (`413`) and verified
   before parsing. It accepts any of several `v1` signatures while a secret rotates, answers `400` never `500`
   for a malformed request, and logs no payload. `tests/unit/emails/test_webhook_signature.py` pins it
   against the `svix` package.
2. **Queue.** Answer `200` at once and queue `process_provider_event(svix_id, payload)`. The payload is
   `events.queued_form`: type, time, `data.email_id`, the `schema` and `log` tags and the detail tokens.
   Recipients, sender, subject and the provider's message can hold an address, and task arguments reach
   failure logs and stored results, so they are not queued. Shapes are checked. Anything else is answered
   `200` and dropped, since a retry would bring the same.
3. **Route** (`events.route`). A store's endpoint speaks only for that store. The platform's routes to
   `public` or an existing store, else the event is dropped.
4. **Match** (`events.process`). The row must match the `log` tag **and** `data.email_id`, so a valid event
   cannot change another row. A `SENT` row without a provider id, or a `QUEUED` one of a type that may have
   left (`may_have_left`), is matched by the tag and takes the id. An event that beats the row retries up to
   four times, then fails.
5. **Dedupe** by `EmailEvent.provider_event_id` (the `svix-id`), unique per schema. The record and its effect
   commit in one transaction under the address's lock (`suppression.lock`), so a lock timeout leaves neither
   and the retry applies it in full.
6. **Effect:**

| Event | Row status | Also |
|---|---|---|
| `email.sent` | unchanged | recorded |
| `email.delivered` | `delivered` | |
| `email.delivery_delayed` | `delayed` | |
| `email.bounced`, type `Permanent` | `bounced` | Suppression (hard bounce, every email) |
| `email.bounced`, other | `delayed` | |
| `email.complained` | `complained` | Suppression (complaint, marketing only) and an opt-out of every marketing type |
| `email.failed` | `failed` | The reason token in `error` |
| `email.suppressed` | `provider_suppressed` | Suppression (provider, every email) |
| `suppression.removed` | (no row) | Lifts holds ([`suppression.md`](suppression.md)) |

- A permanent bounce, provider suppression, failed mail or complaint is also handed to the mail's type
  (`EmailType.on_refusal`) in the same transaction: a campaign ends its subscription on a bounce or
  complaint, and a gift card counts as not delivered on the first three.
- The status only moves forward (`events.RANK`: sent, delayed, delivered, failed, bounced or suppressed,
  complained), because events arrive out of order.
- `detail` keeps the bounce type, failure reason or suppression type as fixed tokens, never an address or
  message. Open and click events are not subscribed; one that arrives is recorded and changes nothing.

## Retention

The store setting `EMAIL_LOG_RETENTION_DAYS` (default 90, `0` keeps everything).
`emails.tasks.purge_expired_email_logs` deletes in batches, in `public` from beat and per store through
`tenant.tasks.fanout_purge_expired_email_logs`, suspended stores included. Events go with their rows.
Suppressions, removal times and the owners' notice marks stay.

The `email-log` block of a privacy policy (`src/page_config/legal_disclosures.py`,
`src/core/templates/legal/email_log.html`) states the store's number of days and what a row holds. The policy
also says why the log is kept (`PRIVACY_EMAIL_LOG_PURPOSE`) and that a suppression, and the hash and time
of its removal, outlive it. **A new field about a recipient, a new use or another retention changes that
text.** Staging anonymisation deletes all these tables, opt-outs included
(`src/devtools/anonymise/rules.py`).

## Tests

Run from the repository root. Tests live in `tests/unit/emails/`, `tests/integration/emails/` and
`tests_mt/`.

| Test | Covers |
|---|---|
| `test_every_type.py` | Every registered type: sample sends, gate and switch behaviour, headers, opt-out, preview equals send. A new type is covered without editing it |
| `test_only_transport_sends.py` | No module outside `transport.py` calls `EmailMessage`, `send_mail`, `mail_admins` and the like, which would skip the switch, opt-out and headers |
| `test_send_each_recipient.py` | Every recipient tried, and what a retry sends |
| `test_webhook_signature.py`, `test_resend_webhook.py`, `tests_mt/test_email_webhook_routing.py` | Verification, queued form, every event's effect, dedupe, matching, cross-schema isolation |
| `test_resend_transport.py`, `test_resend_setup_guard.py` | The request, keys, retry verdicts (HTTP mocked at `requests.post`), the three guards |
| `test_email_log.py`, `tests_mt/test_email_isolation.py` | A row for every outcome, no raw address, retention, the schema each row lands in |
| `store_inboxes/` | The store inbox notices, send test and `suppression.removed` |
| `test_email_pages.py`, `test_switch_admin.py`, `tests_mt/test_platform_email_pages.py` | The admin pages and permissions |
| `test_ops_alerts.py`, `test_domain_tasks.py` | Each sender honours its switch and handles a skip |

Writing a test:

- The contract is proven over probe types (`tests/utils/emails.py`). The `catalogue` fixture swaps the
  registry for the test. Never register a probe type in production code.
- A test that runs a store email needs a store bound: `tests.utils.staff.store_tenant` and
  `bind_store_tenant`.
- A test about what an email says, not whether it is sent, uses the `open_email_gates` fixture.

### Golden files

The `test_golden_render*.py` files record every email as sent, under
`tests/integration/emails/golden/`: subject, recipients, sender, headers, attachments, HTML and text, in
Greek and English.

- A send site that moves onto the pipeline keeps them equal. A deliberate change re-records them in the
  same commit: `GOLDEN_UPDATE=1 uv run pytest <test>` (`tests/utils/golden.py`).
- Add a golden case before moving another domain's send sites.
- `test_golden_render_allauth.py` fails for an allauth type with no case.
  `tests/integration/user/test_allauth_email_store_identity.py` discovers the kinds from the installed
  allauth and fails for one not mapped, and `test_allauth_flows_use_the_pipeline.py` drives the real
  headless endpoints.
- Everything a body prints is pinned except the footer's year. The Greek files need the compiled catalogue
  (`uv run python manage.py compilemessages --ignore=.venv`), and the test fails with that instruction
  rather than recording English.
