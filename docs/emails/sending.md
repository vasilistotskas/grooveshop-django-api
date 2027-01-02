# Emails: sending, gates, the store's switch and opt-out

This page says what `send_email` does, how a store turns an email off, and how a recipient stops
marketing mail. Read it before changing sending, the sender or colours, the store's email pages,
opt-outs or headers. Delivery, logging and failures are in [`delivery.md`](delivery.md).

## `send_email(type_key, obj, *, recipient=None, attachments=(), ref=None, again=False)`

It returns one `Delivery(type_key, status, reason, recipient, subject, log)` per recipient, or a single
skip. `subject` is set for `SENT`, and `log` is the uuid of the `EmailLog` row. `again` only reaches the
builder (`RenderEnv.again`), so the body says it is sent again. `was_sent(deliveries)` says whether any
recipient was sent.

In order:

1. Look up the type (`UnknownEmailType` if absent).
2. A `platform` type runs under `schema_context(public)`. A `store` type needs a bound store and raises
   `StoreRequired` without one, with no fall back to the platform.
3. Check the type's gates in order. The first closed one gives `SKIPPED_FEATURE_OFF`, with its label as
   `reason`.
4. A switchable type the store turned off gives `SKIPPED_SWITCHED_OFF`. A required type never reads the
   switch.
5. Resolve recipients: `recipient`, else `email_type.recipients(obj)`, minus those without an address and
   those the store may not write to without consent. None left gives `SKIPPED_NO_RECIPIENT`.
6. Per recipient: the marketing opt-out (`SKIPPED_OPTED_OUT`), then the suppression list
   (`SKIPPED_SUPPRESSED`, a warning for a required mail), then render in the recipient's language, write
   the `EmailLog` row (`QUEUED`), build headers and deliver. The row becomes `SENT` or `FAILED`.

Every outcome is a row of `EmailLog` ("The email log" in [`delivery.md`](delivery.md)), and a skip is also
a structured log line (`email_type`, `status`, `reason`).

### Failures and retries

A transport failure is logged without the address and re-raised, so the calling task's
`autoretry_for=MAIL_TRANSIENT_ERRORS` applies.

- With several recipients, every one is tried first, and the failures are raised after the loop. One bad
  mailbox never keeps the mail from the next.
- The first failure a task retries (a `MAIL_TRANSIENT_ERRORS` that `is_permanent_failure` does not stop)
  is raised over the others; with none, the first failure is raised. A retry sends only to those not
  sent yet (`emails.log.delivering`), and also tries again a recipient refused for good, which is
  refused again. An address the backend cannot encode (`ValueError`) is not retried.
- The pipeline does not take over business de-duplication. The caller keeps its idempotency claim, and
  a skip is a deliberate no-op, not a failure.

### Many recipients in one request

`send.send_batch(email_type, messages, key=...)` sends built mails (`send.build_message`) of many
recipients in one request of `transport.batch_limit()` messages: 100 on Resend (`POST /emails/batch`),
1 over SMTP. Its caller has asked every recipient's consent, names each mail by its log row's uuid and
the request by its idempotency key, and reads what a failure means, because the rows stay `queued`.
Only `newsletter.delivery` uses it. A batch carries no attachments.

### Attachments

`attachments` is a sequence of `transport.Attachment(filename, content, mimetype)`, attached for every
recipient after the HTML alternative. Nothing logs the bytes. The caller reads the file before calling,
so even a skipped send reads it.

## Language

The resolver states the recipient's language:

| Resolver | Language |
|---|---|
| `customer_of` (an `Order` or `UserAccount`) | Its own `language_code`, else the account's, else the store's |
| Gift card types | The language the card was bought in (`GiftCardPurchase.language_code`), else the buyer's, else the store's. A card staff issued uses its account's |
| `store_operators` | The store's |
| `platform_operators` | `settings.LANGUAGE_CODE` |

`store_operators` is the tenant's `contact_email` and `owner_email` only. A store with neither has nobody
to write to, and `settings.ADMINS` is never used for it. Two different addresses each get their own mail.

A template says nothing outside translation tags, and no recorded English email carries Greek
(`tests/unit/emails/test_templates_speak_the_recipients_language.py`).

### An end, as a day

Something that ends at 00:00 has the previous day as its last day, and a text that gives an end as a day
says that one, in the shop's time: `{% load end_dates %}` and
`{{ card.expires_at|last_day|date:"SHORT_DATE_FORMAT" }}` (`core.utils.dates.last_day`), as the
storefront does. With the hour, show the moment as it is. `tests/unit/core/utils/test_dates.py` refuses a
template that prints `expires_at`, `ends_at` or `valid_until` as a day without it. Check any other end
name yourself.

## Sender

- `From` is `sender.from_address()`, read in the schema of the send. A platform type is
  `"{SITE_NAME}" <DEFAULT_FROM_EMAIL>`. A store type is the store: its own verified domain, else its name
  on the platform's sender.
- A campaign uses `Tenant.newsletter_from_email` when the store set one (`from_address_of`).
- `Reply-To` (`sender.reply_to`) is what the type names, else the store's contact address for a store
  type sent to customers. It is empty for platform types and mail to the store's own staff.

## Colours

`core.utils.email_context.build_email_context` puts the store's colours in the context as `THEME`. They
are literal hex from `tenant.credentials.tenant_email_theme()`, written into `email_base.html`'s
`<style>`, because mail clients drop the `:root` declaration of a CSS variable.

The source is the theme document of the store's **current release**, which the storefront also draws
from, not any `Tenant` column. The mail uses `colors.light.primary.scale`: shade 600 for buttons, links and the header, shade 700
for a button's hover. Nothing else of the theme is read, because the accent and status colours an
unchanged store paints depend on its design, which the API does not know.

- The text on each colour is chosen for it (`builder.contrast.text_on`, the twin of the storefront's
  `actionPair`): white on a button or `#333333` for the header's store name where it reads at 4.5:1, else
  white, ink or black. A hover the text does not read on, or that does not show, is replaced
  (`hover_of`).
- The footer link is the primary colour as text, moved until it reads on the footer
  (`contrast.as_text`), once for light and once for dark.
- A banner's gradient is dark enough for white text end to end, and has its first colour as
  `background-color` first, because Outlook draws no gradient.
- The store's sign-in and staff connect pages wear the same colours
  (`src/admin/templatetags/store_brand.py`).
- `tests/integration/core/email/test_email_theme.py` holds every template to this.

The platform palette (`_DEFAULT_EMAIL_THEME`) is used when:

- the mail renders outside a store's schema (every `platform.*` type);
- the store has no release, or no theme document in it;
- the primary scale is the platform's default, because every new store starts with it, so only a
  different scale is a brand;
- the document cannot be read, or shade 600 or 700 is not `#RRGGBB`. This one is logged as a warning and
  never stops the mail.

The read is `builder.published.published_index`, the cached read the storefront's requests use, so a
warm release costs no query.

## Gates (`gates.py`)

Each gate has a `label`, the reason a store reads (such as "Gift cards feature"), and `is_open()`.

| Gate | Open while |
|---|---|
| `FeatureGate(feature=...)` | `tenant.features.feature_on(feature)`. The name must be in `STORE_FEATURES` |
| `StoreSwitchGate(setting=...)` | A server-side store setting is on (`MYDATA_ENABLED`), declared in `EXTRA_SETTINGS_DEFAULTS` |
| `CarrierGate(carrier=...)` | The `ShippingProvider` with that code is active |
| `RemindersGate()` (`src/cart/emails.py`) | The store sends checkout reminders (`cart.reminder_switch.reminders_are_sent`) |
| `ScheduleGate(entry=...)` | The `scheduler.PeriodicTask` of that name is enabled (read in `public`) and declared in `CELERY_BEAT_SCHEDULE`. A row a deploy removed stays until beat restarts |

## The store's switch

`EmailSwitch` holds one row per type a store turned **off**. A type with no row is on, so a new type needs
no data migration. Only `emails.services.set_switch(user, type_key, enabled=...)` writes it:

- it needs `emails.change_emailswitch`;
- `EmailSwitch.clean` refuses a required type (`email_type_required`) and an unknown one
  (`unknown_email_type`);
- switching a type on removes the row, and both changes are in simple-history with the staff member.

The switched-off keys are cached as `emails:switches:<tenant.cache_generation>`. A write moves the
generation (`tenant.signals.bump_generation_on_email_switch_change`), so the next request or task sees it.
A request that already holds the store row keeps the old list until it ends. The public schema has no
generation and reads the table.

### The store's email pages

`Settings -> Emails` in the store admin (`admin.py`, `switches.py`, `figures.py`). It is a dedicated page,
not a changelist: `EmailSwitchAdmin.changelist_view` is the **status page** and `type_view`
(`type/<key>/`) the page of one email.

**Status page:**

- Tabs by audience ("To customers", "To your team"), a search over key, title and description, and a
  state filter (All, On, Off, Failing), all GET parameters, so a filtered view is a URL.
- Rows are grouped by `EmailType.area` (`switches.AREA_TITLES`; `tests/unit/emails/test_switches.py` fails
  for an area without a title).
- Each row has a badge (**On**, **Required**, **Off: <gate label>**, **Switched off**), the sends of the
  last 30 days with the last time, a **failed** count linking to the filtered log, the switch,
  **Preview** and **Send test**.
- The figures are one aggregate over `EmailLog` (`figures.type_figures`, cached 60 s), so the page costs
  the same queries for any number of types. A test send is not counted.
- A switch posts to `toggle/` (htmx), which calls `set_switch`. A required or unknown type is a `400` or
  `404` and writes nothing.
- The page reads `EmailSwitch` directly, not the cache, so it shows what was just written. It never
  shows an address.

**One email:** the preview, Send test, and the latest 20 sends with the masked recipient, status and what
the provider reported (the `EmailEvent` timeline).

**Send test** (`testsend.py`):

- Mails the signed-in staff member's own address only. No `to` field is read.
- Uses the chosen language, and sample data or a chosen order.
- Skips gates, switch, opt-out and suppression list, so a switched-off email can be checked.
- Goes through the real transport and leaves an `EmailLog` row with `is_test` and `triggered_by_staff`.
  The subject is prefixed `[Test]`, and no business flag is written.
- Each staff member may send `EMAIL_TEST_SENDS_PER_HOUR` (10) per hour, counted per attempt.

**Log** (`EmailLogAdmin`): read only. Filters by email, status, "Failing" (7 or 30 days) and date. The
search box takes an exact address, hashed and matched on `recipient_hash`; other text searches the
subject. So the admin never holds or shows an address.

**Suppression list** (`EmailSuppressionAdmin`): read only except removing a row, after a confirmation that
says the address must also be removed in Resend's dashboard. Resend keeps its own list and a row holds
only a hash, so a removal cannot name the address to Resend. The admin log names who removed it. A row of
a store inbox says which setting names it ("Your store's alerts"). Removing a store inbox from Resend's
list is the platform operators' work, and the store profile then offers a test of the address ("Store
inboxes" in [`suppression.md`](suppression.md)).

**Dashboard:** "Emails failing" in Needs attention counts the last 7 days of failed, bounced, complained
and provider-suppressed rows (`figures.failing_since`).

**Permissions** (`src/tenant/role_scopes.py`): `emails` is in `STORE_SETTINGS_APP_LABELS`, so `ADMIN` and
`OWNER` hold every `emails.*` permission. It is also in `STAFF_READ_ONLY_APP_LABELS`, so `STAFF` only look,
with the switch disabled and no Send test. Platform types are not on these pages.

### The platform admin's page

`PlatformEmailSwitchAdmin`, "Emails" in the platform sidebar's Platform group, is the same admin over
`public`. It lists the `Owner.PLATFORM` types, grouped by receiver ("To stores", "To the platform's
operators"). Every type is required and ungated, so the toggle answers `404`. It has the figures, filter
(All, Failing), preview, Send test, log and suppression list.

Three things differ:

- **Which emails.** `EmailSwitchAdmin.owner` decides which types a page and a type's page serve, so a
  store type's page on the platform is a `404`, and the reverse. `serving_owner()` picks the log filter's
  choices.
- **No orders.** The orders table is not in `public`, so the preview has no order field and a posted order
  id is not read.
- **Where a test is sent.** `testsend.send_test` runs under `owner_schema(email_type)`, so a platform test
  is rendered, logged and sent from `public`.

Every admin URL uses `self.admin_site.name` (`admin` or `platform_admin`), because a fixed `admin:`
namespace would point the platform at the store's. The figures' cache key carries the schema, so the
platform's and a store's page never share an answer (`tests_mt/test_platform_email_pages.py`). The
platform dashboard flags platform mail that failed in the last 7 days.

### The preview (`src/emails/preview.py`)

`type_view` embeds a panel filled by an htmx form (`preview/render/`, POST): language, data (sample data or
one of the ten latest orders), and HTML or text. HTML is shown in a sandboxed `srcdoc` frame.

- A viewer needs the store admin's membership gate and `emails.view_emailswitch`. A real order is offered,
  and a posted id honoured, only with `order.view_order`, because it carries a customer's name and
  address. `is_staff` alone is never enough.
- `build_preview` calls `emails.render.render`, the function `send_email` calls, so the preview is the mail
  sent (`test_preview_matches_send`).
- An order type renders a chosen order when one is picked, else its `sample`; any other type renders its
  `sample`. An order that does not exist, or has no record the email is about (no refund, receipt or
  shipment), is reported, never replaced by sample data.

## Mail sent without consent (`customers.py`)

Law 3471/2006 art. 11(3) lets a store write unasked only to somebody whose address it was given in a
sale. An account is no sale. So a type with `basis` `existing_customer` goes only to an address, or its
account, with a completed purchase (`OrderQuerySet.purchased`: paid or handed over, neither canceled nor
given back). A guest's purchase counts, and so does an account's order naming another address.

- `customers.recipients_of` is the one place that holds the rule. `send_email` asks it on every send, also
  for a `recipient` the caller names, so `send_email` cannot send a type without it (`test_every_type.py`).
  `send_batch` does not ask: its caller has checked consent.
- A `Recipient` with `consented=True` asked for the mail and is not checked: a guest who ticked the
  checkout's reminder box.
- A review request follows a delivered order, which is the purchase. An order whose money all went back
  is none.
- `customers.accounts_that_bought` is the same rule as a filter, for a task that walks the accounts
  (`send_inactive_user_notifications`).
- Send test goes to the staff member, so neither this rule nor the opt-out applies.

## Opt-out (`optout.py`)

Only marketing types honour an opt-out. A person cannot decline a receipt or a security mail.

`EmailOptOut(address_hash, type_key, except_types, source)` is unique per `(address_hash, type_key)`:

| `type_key` | Stops |
|---|---|
| A marketing type's key | That type |
| `*` | Every marketing type |
| `*without_consent` (`MARKETING_WITHOUT_CONSENT`) | Every type sent without consent, later ones too |
| `*newsletter_by_purchases` (`NEWSLETTER_BY_PURCHASES`) | Being chosen for a campaign by one's purchases |

- `optout.covering_keys(email_type)` says which keys cover a type, and `optout.stops(row, email_type)` is
  the one rule: the row covers the type and does not except it.
- `except_types` holds types the person turned back on under a multi-type row. The row stays, so it still
  covers the others and later types. Declining the whole scope again replaces a row with exceptions by a
  new one, with its own date and source.
- A `Recipient` with `consented=True` is not stopped by `*without_consent`, but its own row and `*`
  stop it.
- Staff record the purchase-selection objection with
  `user.services.purchase_selection.object_to_choosing_by_purchases` on the customer's or subscriber's
  page. A customer switches it in `/api/v1/user/email-preferences` without ending a newsletter.
- `address_hash` is HMAC-SHA256 of the address's mailbox (`fold_mailbox`, [`core-patterns.md`](../core-patterns.md))
  under `EMAIL_HASH_KEY`, so the table holds no address. Suppressions, the email log, the inbox notices and
  the reminder proofs key on it too.
- A type with `EmailType.by_topic` is consented to through a topic subscription, not an opt-out row
  ([`topics.md`](topics.md)).

### Tokens and links

`make_token(address, type_key, *, subscription=None)` signs `{schema, h, t}` with `django.core.signing` under
the salt `emails.optout`:

- `a`, the account pk, when the address has an account, because the hash cannot be turned back and the
  address must not travel in a URL;
- for a topic mail, `s` and `tp` (subscription and topic) and `m` (the mail's log row, by which the sender
  counts who left, `on_unsubscribe`).

It names the schema because `SECRET_KEY` is global: a token of one store does not verify on another.
`read_token` raises `InvalidToken` for a bad signature, an expired token (365 days), another store, an
unknown type or one that takes no opt-out.

| URL | Used for |
|---|---|
| `unsubscribe_url`: `<api host>/api/v1/emails/unsubscribe/<token>` | The `List-Unsubscribe` header, for mailbox providers |
| `confirm_url`: `<storefront>[/<locale>]/email/unsubscribe/<token>` | A link in a mail body. The page's button POSTs the token |

A body link never points at the API URL, because a link scanner would follow it.

### When the address changes

`AddressOwnerModel.save` (`src/user/models/address_owner.py`, the base of `UserAccount` and `Order`) gives
the new address what goes along, in the same transaction:

| The change | What goes along | By |
|---|---|---|
| An account moves to an address it verified | Every row of the old address | `subscription.carry_opt_outs` |
| Any other: an unproven account's address corrected, a superuser's edit, an order's edit | Only `*without_consent`, and only if that order or account recorded the refusal itself | `subscription.carry_refusal` |

- **Recorded itself** is the column `recorded_marketing_refusal` on the order and account, set by
  `refuse_marketing_without_consent`. The opt-out row cannot say it, because a second refusal keeps the
  first date and source. Nothing clears it, and no API answer, form or export shows it, because "no" does
  not mean the customer may be written to.
- What goes along is what the old address refuses now, `except_types` included.
- An edit proves nothing about either mailbox. A wider carry would show one person's choices in another's
  preferences, or withdraw a consent the new address's owner gave. So never `*` and never a type's own row.
- It only adds. A row the new address has stands, and of two rows of one scope only types both except stay
  excepted. The old address keeps its rows. A carried row keeps its date and source.
- The old address and column are read from the locked row, so of two saves the second leaves the address
  the first wrote. An account save writes the address only when that copy changed it or names it. A save
  of the whole row of either an account or an order leaves `recorded_marketing_refusal` as the row holds
  it.
- A queryset `update()` carries nothing, and erasure uses it. An unproven account corrected to an address
  that has an account carries nothing, and neither does a corrected sign-up address, which records its
  refusal when the account is made ([`allauth-schema.md`](../allauth-schema.md)).

### Lock order

Take the cart, then the account, then the orders, then the address's opt-outs. Preferences, unsubscribe
from everything, checkout refusal and address change all lock the account first
(`subscription.lock_account`) and use the address it has then. At checkout the account follows the cart
([`creation.md`](../order/creation.md)). A first provider sign-up claims the guest orders before recording
its refusal (`user.adapter.SocialAccountAdapter.save_user`), because a repeated guest checkout holds one.

### Refusing where the address is collected

Art. 11(3) allows this mail only to a buyer who could refuse free of charge when the address was
collected. Order creation and every sign-up take the refusal:

| Where | Field | Written by | `source` |
|---|---|---|---|
| `POST /api/v1/order` | `marketingOptOut` (default `false`) | `CheckoutService._refuse_marketing`, for the order's email and a signed-in buyer's account's | `checkout` |
| `POST /_allauth/app/v1/auth/signup`, `.../webauthn/signup`, `.../provider/signup`, allauth's pages | `marketing_opt_out` | `StoreSignupForm.signup` | `signup` |
| Any request that creates an account, `.../provider/token` included | Header `X-Marketing-Opt-Out: 1` | The same form, or `SocialAccountAdapter.save_user` when none is needed | `signup` |

All go through `user.services.subscription.refuse_marketing_without_consent`, the one writer of
`*without_consent`, in the order's or account's transaction, so a rolled-back order records nothing.

- It stops only mail nobody asked for. A confirmed newsletter, product alert or guest reminder rests on
  consent, so no subscription ends and `marketing_opted_out_at` is not set.
- `false` or no value changes nothing and never lifts a refusal.
- "Off" in the preferences for a covered type writes the type's own row, which withdraws a consent given
  elsewhere too.
- A repeated checkout answered with its unpaid order records its refusal. A repeated agent checkout is
  answered before its body is read: the first call recorded it.
- A sign-up records its refusal when the account is made. One never finished, or whose address has an
  account, records nothing.
- Anyone can type any address. A refusal only stops mail, and no answer says whether an address refused
  before.
- **The header** covers a provider sign-up, which usually needs no form: the shopper ticks the box, goes to
  Google, and allauth makes the account from the token. The storefront keeps the choice and sends it with
  every request that can create an account, like `X-Referral-Code`
  ([`loyalty-referrals.md`](../loyalty-referrals.md)). Only `1` refuses, and a sign-in creates nothing.
- The header is written with the account, unlike the referral read on `user_signed_up`, because the
  provider token view and callback run outside a request transaction (`urls._atomic`).
- It is not in `CORS_ALLOW_HEADERS`, so a browser on another origin cannot send it, and it needs no edge
  proof because it can only stop mail. Allauth's own redirect flow creates the account on the provider's
  callback, which carries no header, and the storefront does not use that flow.

### The unsubscribe endpoint

`POST /api/v1/emails/unsubscribe/<token>` is the RFC 8058 one-click target.

- It records `EmailOptOut` (source `one_click`) for the token's type, or every marketing type for `*`. For
  a topic type it ends the topic ([`topics.md`](topics.md)). It answers `200` with no body and is
  idempotent.
- The confirm page's main button and a provider's one-click both use this type-only POST and are recorded
  as `one_click`.
- A forged, tampered, expired or other-store token, an unknown type or one that takes no opt-out all
  answer `400 unsubscribe_token_invalid`, and only the log says why.
- No authentication and no CSRF check, since a mailbox provider sends neither. The body is not read.
  Throttled per client address (`email_unsubscribe`, fail open).
- **A `GET` never opts anyone out.** Link scanners and some mail clients open URLs with GET, so it answers
  `302` to the storefront confirm page in the store's default language, without reading the token. An
  invalid token shows there, from the POST's `400`. It is throttled like the POST.

`POST /api/v1/emails/unsubscribe/<token>/all` (`unsubscribeFromAllMarketingEmail`) is the page's second
button, "stop all marketing emails from the store". It has the same auth, throttle and answers, takes any
valid token of the store (source `link`), and writes in one transaction
(`unsubscribe_from_all_marketing`):

- `EmailOptOut("*")`, and for an account (`a`) `marketing_opted_out_at`, both through
  `opt_out_of_marketing`;
- the end of every ACTIVE or PENDING topic subscription writing to the mailbox, guests' included, so a
  confirmation link already sent cannot undo it;
- also the rows the token names (`a`, `s`), whatever address they write to now, and an opt-out for the
  address that account has today.

### `EMAIL_HASH_KEY`

It is required in production and staging, and the process refuses to start without it. Development and CI
get a fixed insecure key. Generate one with `secrets.token_urlsafe(48)` and keep it with the other
platform secrets. It is separate from `SECRET_KEY` because rotating that must not orphan opt-outs.
**Changing `EMAIL_HASH_KEY` forgets every opt-out** and breaks outstanding unsubscribe links, so do not
rotate it casually.

## Headers (`headers.py`)

`build_headers(email_type, recipient)` decides by audience, then kind. Only `customer` mail is list mail:
staff and operators get none. For customers:

| Mail | Headers |
|---|---|
| Transactional | `List-ID: <{list_id}.{store domain}>` and, with a store contact address, `List-Unsubscribe: <mailto:...>`. Never `List-Unsubscribe-Post` |
| Marketing | `List-Unsubscribe` (the `mailto:` form, when there is one, and the https URL), `List-Unsubscribe-Post: List-Unsubscribe=One-Click`, `List-ID` (RFC 2369, RFC 8058, Google's bulk-sender rules) |
| Transactional that tells of the consent to a marketing type (`unsubscribes_from`, `cart.reminder_consent_notice`) | The marketing headers, opting out of the named type. `freeze` refuses a name that is no registered marketing type |

The one-click URL is the pipeline's own. The re-engagement body links to the confirm page of its type
(`optout.confirm_url`), and product-alert bodies carry no unsubscribe link. Only `build_headers` calls
`build_list_unsubscribe_headers` and `build_transactional_list_headers`.

## Header safety

A subject is the only header built from data a store writes. `render.clean_header_text` turns each
whitespace run, line breaks included, into one space, drops control characters and caps at 200, so a name
holding `\r\nBcc: x` cannot add a header. Django's `BadHeaderError` is the backstop for an address with a
line break. Data pieces reach a subject through the context builder, never by concatenating at a call
site.

## allauth mail

allauth calls `user.adapter.UserAccountAdapter.send_mail`. The adapter looks the prefix up in
`user.emails.ALLAUTH_TYPES`, where an unknown prefix raises `KeyError`, so a mail a later allauth adds
never goes out unbranded. It queues `user.tasks.send_allauth_email_task`, which calls `send_email`. The
task exists because allauth's own `send_mail` talks SMTP inside the view, where a 421 would fail the
sign-up.

- The 20 types are `account.*` (13), `mfa.*` (5) and `social.*` (2), declared in `src/user/emails.py`
  through `_allauth_email`, which fills the prefix map.
- All are customer, transactional and **required**: a store cannot turn off a sign-in code or security
  notice.
- Templates are `src/core/templates/emails/{account,mfa,social}/`. Security notices share
  `emails/base/security_notice` and the plain-text footer `account_message.txt`. The two sign-up
  confirmations share the `email_confirmation` pair, which names the account when there is one.
- What crosses the queue is `AllauthMail`: address, language, account pk and the context keys the
  templates read (`ALLAUTH_CONTEXT_KEYS`), as text. The request, account row and reset key are dropped.
- The language is the account's when allauth names one, else the visitor's. Storefront links get that
  language (`localize_storefront_url`).
- The task's `context` is a sensitive kwarg, so a reset link or code never reaches the failure log. An
  account deleted before the task runs gets no mail.
- The subject is the type's msgid with no store prefix, because the `From` carries the store's name.
