# Emails: sending, gates, the store's switch and opt-out

## `send_email(type_key, obj, *, recipient=None, attachments=(), ref=None, again=False)`

Returns one `Delivery(type_key, status, reason, recipient, subject, log)` per
recipient (`subject` is the one that went out, for `SENT`; `log` is the uuid of
its `EmailLog` row), or a single skip. `again` only reaches the builder
(`RenderEnv.again`): the body says that the mail is sent again. `was_sent(deliveries)` says whether any recipient was sent. In order:

1. The type is looked up (`UnknownEmailType` if absent).
2. **Owner.** A `platform` type runs under `schema_context(public)`. A
   `store` type needs a bound store and raises `StoreRequired` without one:
   there is no fall back to the platform.
3. **Gates**, in the order the type lists them. The first closed one gives
   `SKIPPED_FEATURE_OFF` with its label as `reason`.
4. **Switch.** A switchable type the store turned off gives
   `SKIPPED_SWITCHED_OFF`. A required type never reads the switch.
5. **Recipients**: `recipient`, else `email_type.recipients(obj)`, less those
   without an address and those the type may not be sent to without their
   consent (see Mail sent without consent). None left gives
   `SKIPPED_NO_RECIPIENT`.
6. Per recipient: **opt-out** (marketing only, `SKIPPED_OPTED_OUT`), the
   **suppression list** (`SKIPPED_SUPPRESSED`; a required mail that is blocked
   is logged as a warning), then
   `render` in `recipient.language`, the `EmailLog` row (`QUEUED`),
   `build_headers`, and `transport.deliver`; the row becomes `SENT` (with
   the transport's `Receipt`) or `FAILED`.

A transport failure is logged (no address in the line) and re-raised, so the
calling task's own `autoretry_for=MAIL_TRANSIENT_ERRORS` applies. With
several recipients (a store's contact and owner addresses), every one is
tried first: one refused or unreachable mailbox never keeps the mail from the
next, and the failures are raised after the loop (`send._send`). The first
one a mail task retries is raised over the others: one of
`core.retry.MAIL_TRANSIENT_ERRORS` that `core.retry.is_permanent_failure`
does not stop (a `ValueError` for an address the backend cannot encode is
neither). So the task retries, and its copy sends only to the recipients not
sent yet (`emails.log.delivering`: a row the provider has is not sent
again); with none, the first failure. A retry also tries again a recipient refused
for good, which is refused again. A single recipient's failure is raised as
it always was. The
caller keeps its idempotency claim and its bookkeeping: the pipeline does
not take over business de-duplication. A task that reports sent or not
maps the `Delivery` list itself (`was_sent`): a skip is a deliberate no-op,
not a failure.

### Many recipients in one request

`send.send_batch(email_type, messages, key=...)` sends the built mails
(`send.build_message`) of many recipients in one request of
`transport.batch_limit()` messages: 100 on Resend (`POST /emails/batch`), 1 over
SMTP. It does for a list what `deliver_to` does for one: the log rows, the same
sender, headers and hidden tags. Its caller has asked every recipient's consent,
names each mail by the uuid of its log row and the request by its idempotency
key, and reads what a failure means, since the rows stay `queued` then. Only
`newsletter.delivery` uses it. A batch carries no attachments.

### Attachments

`attachments` is a sequence of `emails.transport.Attachment(filename,
content, mimetype)`, attached to the message of every recipient after the
HTML alternative. The `content` bytes are `repr=False` and nothing logs them.
The caller reads the file (a receipt PDF) before calling, so a send that is
skipped still reads it.

Every outcome is also a row of `EmailLog` (see The email log in [`delivery.md`](delivery.md)); a skip is a
row with its status and `reason` and no recipient work, and is still a
structured log line (`email_type`, `status`, `reason`).

### Language

The language is the recipient's. The resolvers state it: `customer_of`
(an `Order` or a `UserAccount`: its own `language_code`, else the account's,
else the store's), the gift card types (the language the card was bought in,
`GiftCardPurchase.language_code`, else the buyer's, else the store's; a card
staff issued, its account's), `store_operators` (the store's), `platform_operators`
(`settings.LANGUAGE_CODE`). `store_operators` is the bound tenant's
`contact_email` then `owner_email` and nothing else: a store with neither
has nobody to write to, and `settings.ADMINS` is never used for it. When
both exist and differ, each gets its own mail.

A template says nothing outside translation tags, and no recorded English
email carries Greek
(`tests/unit/emails/test_templates_speak_the_recipients_language.py`).

### An end, as a day

Something that ends at 00:00 has the day before as its last. A text that gives an end as a
day says that one, in the shop's time: `{% load end_dates %}` and
`{{ card.expires_at|last_day|date:"SHORT_DATE_FORMAT" }}` (`core.utils.dates.last_day`), as the
storefront does. One that gives the hour too shows the moment as it is.
`tests/unit/core/utils/test_dates.py` refuses a template that prints `expires_at`, `ends_at` or
`valid_until` as a day without it; an end under another name is yours to remember.

### Sender

`From` is `emails.sender.from_address()` read in the schema the
send runs under, so a platform type is sent as `"{SITE_NAME}"
<DEFAULT_FROM_EMAIL>` and a store type as the store (its own verified domain,
else its name on the platform's sender). A campaign's is
`Tenant.newsletter_from_email` when the store set one (`from_address_of`). `Reply-To` (`sender.reply_to(email_type, obj)`) is what the type names
(`EmailType.reply_to`), else the store's contact
address for a store type sent to customers, and empty for a platform type
and for mail to the store's own staff.

### Colours

`core.utils.email_context.build_email_context` puts the store's colours in
the context as `THEME`, resolved by `tenant.credentials.tenant_email_theme()`
to literal hex that `email_base.html` writes into its `<style>` block: mail
clients drop the `:root { --x: ... }` declaration, so CSS custom properties
cannot carry a colour.

The source is the store's theme document in its CURRENT release, the same
one the storefront draws its look from, not any `Tenant` column. The mail
wears `colors.light.primary.scale` shade 600 (buttons, links, the header) and
shade 700 (a button's hover). Nothing else of the theme is read: the accent
and the status colours are stored as the colour a store paints, and what an
unchanged store paints depends on its storefront design, which the API does
not know.

The text on each of those colours is chosen for the colour, by the
storefront's rule for its own buttons (`builder.contrast.text_on`, the twin of
`actionPair` in the storefront's `shared/theme/compile.ts`): the text the mail
has always had there (white on a button, the body's `#333333` for the store's
name in the header) wherever it reads at 4.5:1, else white, ink or black. A
hover the text does not read on, or that does not show, is replaced by one that
does (`hover_of`). The green of the secondary button follows the same rule. The
footer's link is the primary colour as text: itself where it reads on the
footer, else moved away from it until it does (`contrast.as_text`), once for the
light scheme and once for the dark one. A banner's gradient is dark enough for
its white text from end to end and has its first colour as `background-color`
before it, since Outlook draws no gradient
(`tests/integration/core/email/test_email_theme.py` holds every template to it).
The store's sign-in pages and the staff connect pages wear the same colours, the
same button text and the footer link's colours on their own links
(`src/admin/templatetags/store_brand.py`).

The platform palette (`_DEFAULT_EMAIL_THEME`) is used when

- the mail renders outside a store's schema (every `platform.*` type renders
  under `public`; a task with no tenant has none);
- the store has no release, or its release has no theme document;
- the primary scale is the platform's default scale (the one a new store
  starts with, read from the catalogue pinned with the seeds): a store has a
  scale whether or not its merchant chose one, so only a scale that differs
  is a brand;
- the document cannot be read or shade 600 or 700 is not `#RRGGBB`. This is
  logged as a warning (not for the first three, which are normal) and never
  stops the mail.

The read is `builder.published.published_index` for the default language,
the cached chrome read the storefront's own requests use, so a warm release
costs no query and mail adds no cache of its own.

## Gates (`gates.py`)

Each gate has a `label` (the reason a store reads, "Gift cards feature")
and `is_open()`. All are frozen, keyword-only dataclasses.

| Gate | Open while |
|---|---|
| `FeatureGate(feature=...)` | `tenant.features.feature_on(feature)`; the name must be in `STORE_FEATURES` (checked when the gate is built). |
| `StoreSwitchGate(setting=...)` | a server-side store setting is on (`MYDATA_ENABLED`); the name must be declared in `EXTRA_SETTINGS_DEFAULTS`. |
| `CarrierGate(carrier=...)` | the `ShippingProvider` with that code is active. |
| `RemindersGate()` (`src/cart/emails.py`) | the store sends checkout reminders (`cart.reminder_switch.reminders_are_sent`). |
| `ScheduleGate(entry=...)` | the `scheduler.PeriodicTask` of that name is enabled (read in `public`) and the entry is declared in `CELERY_BEAT_SCHEDULE` (a row a deploy removed stays until beat restarts). |

## The store's switch

`EmailSwitch` is sparse: one row per type a store turned **off**. A type
with no row is on, so a new type needs no data migration. Rows are written
only through `emails.services.set_switch(user, type_key, enabled=...)`:
it needs `emails.change_emailswitch`, and `EmailSwitch.clean` refuses a
required type (`email_type_required`) and an unknown one
(`unknown_email_type`). Switching a type on removes the row. Both changes
are in simple-history with the staff member.

The list of switched-off keys is cached as
`emails:switches:<tenant.cache_generation>`; a write moves the generation
(`tenant.signals.bump_generation_on_email_switch_change`), so the next
request or task sees it. A request that already holds the store row keeps
the old list until it ends. The public schema has no generation and reads
the table directly.

### The store's email pages (`src/emails/admin.py`, `src/emails/switches.py`, `src/emails/figures.py`)

`Settings -> Emails` in the store admin. A dedicated page, like the text
editor, not a changelist: `EmailSwitchAdmin.changelist_view` is the **status
page** and `type_view` (`type/<key>/`) the page of one email.

**Status page.** Two tabs by `EmailType.audience` ("To customers", "To your
team"), a text search over key, title and description, and a state filter (All,
On, Off, Failing), all GET parameters so a filtered view is a URL. Rows are
grouped by `EmailType.area` (`switches.AREA_TITLES`, one title per area;
`tests/unit/emails/test_switches.py` fails when a type is declared in an area
with none). Each row has a badge (**On**, **Required** with no switch, **Off:
<gate label>**, **Switched off**), what it sent in the last 30 days (a
count, and the time of the last send), a **failed** count linking to the log
filtered to that email, the switch, **Preview** (its page) and **Send test**.
The figures are one aggregate over `EmailLog` for the whole store
(`figures.type_figures`, grouped by type, `@dashboard_query("emails:figures:v1",
ttl=60)` with no `depends_on`, because log writes never stop), so the page
costs the same queries for 2 types and for 30
(`tests/integration/emails/test_email_pages.py`). A test send is not counted.
A switch posts to `toggle/` (htmx), which calls `set_switch` and answers with
the row; a required or unknown type is a 400 or 404 and writes nothing. The
page reads `EmailSwitch` directly, not the pipeline's cached list, so it shows
what was just written. The page never shows an address.

**One email.** The preview (below), **Send test**, and its latest 20 sends with
the masked recipient, the status and what the provider reported (the
`EmailEvent` timeline), in a table that scrolls sideways on a phone.

**Send test** (`src/emails/testsend.py`, `test_send_view`) mails the email to the
signed-in staff member's own address and to nobody else (the request's `to`,
`email` or `address` fields are never read), in the chosen language and from
the sample or a chosen order. It skips the gates, the switch, the opt-out and
the suppression list, so a switched-off email can be checked, goes through the
real transport and leaves an `EmailLog` row with `is_test` and
`triggered_by_staff`; the subject is prefixed `[Test]`; no business flag is
written. Each staff member may send `EMAIL_TEST_SENDS_PER_HOUR` (10) per hour
(counted per attempt, in the cache).

**Log** (`EmailLogAdmin`): read-only, filters by email, status, "Failing" (7 or
30 days) and date; the search box takes an **exact address**, hashed here and
matched on `recipient_hash` (any other text searches the subject), so the admin
never holds or shows an address. **Suppression list** (`EmailSuppressionAdmin`):
read-only except removing a row, behind the standard delete confirmation whose
dialog says the address must also be removed in Resend's dashboard (Resend
keeps its own list, and a row holds only a hash, so a plain removal cannot
name the address to Resend); the admin log names the actor. A row of one of
the store's own inboxes says which setting names it (the "Your store's
alerts" column). Removing a store inbox from Resend's list is the platform
operators' work, in Resend's dashboard, and the store profile offers a test
of an address once it is unblocked (see Store inboxes on the suppression
list in [`delivery.md`](delivery.md)).

Permissions (`src/tenant/role_scopes.py`): `emails` is in `STORE_SETTINGS_APP_LABELS`,
so ADMIN and OWNER hold every `emails.*` permission (switch, send a test, remove a
suppression); it is also in `STAFF_READ_ONLY_APP_LABELS`, so STAFF only **look**
(the page, the log and the suppression list, with the switch disabled and no
Send test). The audit of a switch is the simple-history row with the staff member
(`EmailSwitch.history`). Platform types (`Owner.PLATFORM`) are not on these pages.

**The control plane's page** (`PlatformEmailSwitchAdmin`, `Settings`-like
entry "Emails" in the platform sidebar's Platform group, registered because
`emails` is in `PLATFORM_APP_LABELS`). It is the same admin over the `public`
schema: the `Owner.PLATFORM` types, grouped by who receives them ("To stores",
"To the platform's operators") instead of by area and tabs, with the same
badge ("Required": every platform type is required and ungated, so nothing
can be switched and the toggle answers 404), figures, filter (All, Failing),
preview, Send test, log and suppression list. Three things differ because the
schema does:

- **Which emails.** `EmailSwitchAdmin.owner` is `Owner.STORE` and the
  platform subclass's is `Owner.PLATFORM`: it decides which types the page and
  a type's page serve (a store type's page on the platform, and the reverse, is
  a 404), and `switches.switch_groups(owner=...)` groups them. The log and the
  suppression list are one admin class on both sites; `serving_owner()` (the
  schema in use) picks the email filter's choices.
- **No orders.** A platform email is about no order and the orders table is not
  in `public`: the preview form has no order field and a posted order id is not
  read (`_may_pick_orders`).
- **Where a test is sent from.** `testsend.send_test` runs under
  `owner_schema(email_type)`, as `send_email` does, so a platform email's test is
  rendered, logged (`is_test`) and sent from `public` whatever schema the request
  is in. The operator receives it at their own address, throttled per operator.

Every admin URL the pages build is looked up on `self.admin_site.name`
(`admin` or `platform_admin`), and the templates take theirs from the view,
because a fixed `admin:` namespace would point the platform at the store's.
The figures are cached under a key that carries the schema
(`tenant.cache.make_tenant_key`), so the platform's page and a store's never
share an answer (`tests_mt/test_platform_email_pages.py`). The platform
dashboard flags the platform's own mail that failed in the last 7 days
(`PlatformAlerts`, from the `public` log) next to the "no Resend key" alert.

**Dashboard.** "Emails failing" in the store dashboard's Needs attention card
counts the last 7 days of failed, bounced, complained and provider-suppressed
rows (`figures.failing_since`, in `attention_counts`), and opens the log under
the same filter.

### The preview (`src/emails/preview.py`)

`EmailSwitchAdmin.type_view` embeds a panel that an htmx form fills
(`preview/render/`, POST only): a language, the data (sample data, or one of
the store's ten most recent orders) and HTML or text. HTML is shown in a
sandboxed `srcdoc` frame, text in a `pre`. A viewer needs the admin site's own
tenant-membership gate and `emails.view_emailswitch`; the choice of a real order
is offered, and a posted order id honoured, only with `order.view_order`,
because an order carries a customer's name and address; `is_staff` alone is never
enough.

`build_preview` calls `emails.render.render`, the function `send_email`
calls, so the preview is the mail that is sent (`test_preview_matches_send`
sends each order email and compares): from a chosen order for the order types
(`order.emails.previews.ORDER_EMAIL_KEYS`, found through `preview_object`), else from
the type's own `sample`. An order that does not exist, or that has no record
the email is about (no refund, no receipt, no shipment), is reported and never
replaced by sample data.

## Mail sent without consent (`customers.py`)

Law 3471/2006 art. 11(3) lets a store write unasked only to somebody whose
address it was given in a sale. An account is no sale. So a type whose `basis` is
`existing_customer` goes only to an address, or the account that has it, with a
completed purchase: `OrderQuerySet.purchased`, paid or handed over and neither
canceled nor given back. A guest's purchase with the address counts, and so does
an account's order that names another address.

- `customers.recipients_of(email_type, recipients)` is the one place that holds
  the rule. `send_email` asks it on every send, for the type's own `recipients`
  and for a `recipient` the caller names, so a type added later cannot be sent
  without it (`test_every_type.py` runs each such type against an address that
  never bought).
- A `Recipient` with `consented=True` asked for the mail and is not checked: a
  guest who ticked the checkout's reminder box.
- A review request follows a delivered order, which is the purchase. An order
  whose money all went back since is none, so its request is skipped unless the
  buyer has another.
- `customers.accounts_that_bought(accounts)` is the same rule as a filter, for a
  task that walks the accounts (`send_inactive_user_notifications`): without it
  every run would try, and log a skip for, each account that never bought.
- The admin's Send test goes to the staff member who asks for it, so neither this
  rule nor the opt-out is asked.

## Opt-out (`optout.py`)

Only marketing types honour an opt-out; a receipt or a security mail is not
something a person can decline.

- `EmailOptOut(address_hash, type_key, except_types, source)` is unique per
  `(address_hash, type_key)`. `type_key` is a marketing type's key, `*`
  for every marketing type, `*without_consent`
  (`MARKETING_WITHOUT_CONSENT`) for every one sent without the recipient's
  consent (`basis` `existing_customer`), types added later included, or
  `*newsletter_by_purchases` (`NEWSLETTER_BY_PURCHASES`) for an objection to
  being chosen for a newsletter campaign by one's purchases alone.
  `optout.covering_keys(email_type)` says which keys cover an email type, and
  `optout.stops_choosing_by_purchases(row)` says whether a row stops choosing
  newsletter readers by their purchases. Staff record the purchase-selection
  objection through `user.services.purchase_selection.object_to_choosing_by_purchases`
  on the customer's page (`UserAdmin`) or the newsletter subscriber's page
  (`UserSubscriptionAdmin`), and a customer switches the same preference on
  or off in `GET`/`PATCH /api/v1/user/email-preferences` without ending their
  newsletter or affecting other email types.
- `except_types` holds the types the person turned back on under a row for
  several types. The row stays, so it still covers the others and the types
  added later. `optout.stops(row, email_type)` is the one rule (the row covers
  the type and does not except it); the send, the preferences and the cart's
  receiver read it or the same column. Declining the whole scope again (an
  unsubscribe from everything, a refusal at a later checkout) replaces a row
  that has exceptions with a new one, dated and sourced as the new choice.
- `is_declined_by(recipient, email_type)` is what `send_email` asks. A
  `Recipient` with `consented=True` asked for this very mail (a guest who ticked
  the checkout's reminder box), so `*without_consent` does not stop it; its own
  row and `*` do.
- `address_hash(address)` is HMAC-SHA256 of the address's mailbox
  (`core.utils.email.fold_mailbox` of the stripped address,
  [core patterns](../core-patterns.md)) under `settings.EMAIL_HASH_KEY`: the
  table holds no address. The suppressions, the email log, the store-inbox
  notices and the checkout reminder's proofs key on it too.
- `make_token(address, type_key, subscription=None)` signs `{schema, h, t}`
  (plus `a`, the account pk, when the address belongs to an account: the hash
  cannot be turned back into an account and the address must not travel in a
  URL; plus `s` and `tp`, the subscription and its topic, for a mail sent by
  topic, and `m`, the uuid of that mail's log row, by which its sender counts who
  left through it, `EmailType.on_unsubscribe`) with `django.core.signing` under the salt `emails.optout`. It names
  the schema because `SECRET_KEY` is global: a token from one store does not
  verify on another. `read_token` raises `InvalidToken` for a bad signature,
  an expired token (365 days), another store, an unknown type or a type that
  takes no opt-out.
- `unsubscribe_url(recipient, email_type)` builds
  `<api host>/api/v1/emails/unsubscribe/<token>` (`UNSUBSCRIBE_PATH`); `EmailUnsubscribeView` serves it (below). It is the
  URL of the `List-Unsubscribe` header, for mailbox providers.
- `confirm_url(recipient, email_type, *, language)` builds the storefront page
  a link in a mail BODY opens: `<storefront>[/<locale>]/email/unsubscribe/<token>`
  (`CONFIRM_PATH`, through `get_tenant_frontend_url`), carrying the same
  token. The page shows a button that POSTs the token to the endpoint
  (through the storefront proxy). `confirm_url_for_token` is the same URL for
  a token already in hand. A body link never points at the API URL: a link
  scanner would follow it.

### Marketing sent by topic

A type with `EmailType.by_topic` is consented to through a topic subscription,
not through an opt-out row of its own: see [`topics.md`](topics.md), with the
table of what may be mailed after each event.

### While the release before `except_types` still serves

The column is additive (`emails` `0012`, `db_default` an empty list), and the
old pods do not know it. Until the last one exits:

- they read a `*` row as covering every type, so a type turned back on is not
  sent by an old pod, and the preferences page one answers shows it off;
- one that lifts a type replaces the `*` row with a row per other type, the
  excepted ones included. Such rows, like all the ones split that way before,
  stay as they are and still work: each stops its own type, and a type added
  later is not covered;
- they do not know `*without_consent` either, and go on sending what it
  refuses. No refusal can be made before the storefront that offers it ships,
  which is after this release has replaced every worker; so on a rollback, roll
  back the storefront first.

### When the address changes

`AddressOwnerModel.save` (`src/user/models/address_owner.py`), the base of
`UserAccount` and `Order`, gives the new address what goes along, in the
transaction that changes it, so every path comes through it. How much depends on
whether the person proved that the new address is theirs:

| The change | What goes along | By |
|---|---|---|
| An account's email moves to an address the account verified (allauth's change of email, once its code is answered) | every row of the old address | `subscription.carry_opt_outs` |
| Any other: the address of an account that proved none yet, corrected before its code is answered (`POST /_allauth/app/v1/account/email`), an account's edited by a superuser, an order's edited by its buyer or by staff | only `*without_consent`, and only when that order or account recorded such a refusal itself | `subscription.carry_refusal` |

- **Recorded itself** is a column of the order and of the account,
  `recorded_marketing_refusal`. `subscription.refuse_marketing_without_consent`
  sets it with the refusal: a checkout on the order and on the signed-in buyer's
  account, a sign-up on the account, also when the address already refused. The
  row of the address cannot say it: a second refusal leaves the first one's date
  and source, and another order's refusal is the same row.
- Nothing clears the column. What goes along is what the old address refuses at
  that moment, its `except_types` included, so a type its owner turned back on
  since stays on. No API answer, form or admin export shows it, because "no" there
  does not mean that the customer may be written to.
- An edited address proves nothing about either mailbox. A wider carry would show
  one person's choices in another's preferences (type a stranger's address, then
  correct it to yours), and would withdraw a consent the owner of the new address
  gave elsewhere, such as a guest's tick for the checkout reminder: so never `*`
  and never a type's own row.
- It only adds. A row the new address has stands, and of two rows of one scope
  only the types both except stay excepted.
- The old address keeps its rows: a mistyped one may be somebody else's, and a
  refusal only stops mail. A carried row keeps the date and the source.
- The old address and the column are the ones the row holds once it is locked, not
  the ones the instance was read with, so of two saves at once the second leaves the
  address the first one wrote.
- A save of an account writes the address only when that copy changed it, or when
  the save names it (`UserAccount.save`): a copy read before a change does not write
  the old address back. An order needs no such rule: the only saves of a whole
  order, the API's `PUT`/`PATCH` and the admin form, read it under its row lock.
  A save of the whole row, of either, leaves the column as the row holds it.
- A queryset `update()` carries nothing: erasing a person's data uses it.
- An unproven account corrected to an address that has an account carries nothing:
  allauth changes nothing then, and answers the same.
- A sign-up whose address is corrected carries nothing: its account is made when its
  code is entered ([`allauth-schema.md`](../allauth-schema.md)), and its refusal is
  recorded then, for the address it has then.

### Lock order

The cart, the account, the orders, and last the opt-outs of an address: the
preferences, an unsubscribe from everything, a refusal at the checkout and a change
of address all take the account's row first (`subscription.lock_account`), and use
the address it has once locked. At the checkout the account comes right after the
cart ([`creation.md`](../order/creation.md)). A first sign-up through a provider
claims the guest orders of its address before it records its refusal
(`user.adapter.SocialAccountAdapter.save_user`), because a guest's repeated
checkout holds one of them when it refuses.

### Refusing where the address is collected

Law 3471/2006 art. 11(3) allows marketing mail without consent only to a buyer
who could refuse it, free of charge, when their address was collected as well as
in every message. Order creation and every sign-up take that refusal:

| Where | Field | Written by | `source` |
|---|---|---|---|
| `POST /api/v1/order` | `marketingOptOut` (optional boolean, default `false`) | `CheckoutService._refuse_marketing`, for the order's email and, signed in, the buyer's account's too, whoever the order belongs to | `checkout` |
| `POST /_allauth/app/v1/auth/signup`, `.../auth/webauthn/signup`, `.../auth/provider/signup`, and allauth's own pages | `marketing_opt_out` (optional boolean) | `user.signup_form.StoreSignupForm.signup`, for the account's email | `signup` |
| any request that creates an account, `POST /_allauth/app/v1/auth/provider/token` included | the header `X-Marketing-Opt-Out: 1` | the same form, or `user.adapter.SocialAccountAdapter.save_user` when the sign-up needs no form | `signup` |

All go through `user.services.subscription.refuse_marketing_without_consent`,
the one writer of `*without_consent`, in the order's or the account's own
transaction: an order that is refused or rolled back records nothing.

- It stops the mail nobody asked for and nothing else. A confirmed newsletter, a
  product alert and a guest's checkout reminder rest on consent, withdrawn in its
  own place, so no topic subscription ends and `marketing_opted_out_at` (every
  marketing email) is not set.
- `false`, or no value, changes nothing: it never lifts an earlier refusal.
- An explicit "off" in the preferences for a type this refusal covers says more:
  it writes the type's own row, which withdraws a consent given elsewhere too (a
  guest's tick for the checkout reminder).
- A repeated checkout that is answered with its unpaid order records the refusal
  it carries. A repeat of an agent checkout is answered before its body is read:
  the call that placed the order recorded what it said.
- A sign-up records its refusal when its account is made, which for one that needs a
  code is when the code is entered. One that is never finished, or whose address has
  an account, records nothing.
- Anyone can type any address. A refusal only stops mail, so that is accepted,
  and no answer says whether an address refused before.
- **The header** is for a sign-up through a provider, which usually needs no form:
  the shopper ticks the box on the sign-up page, goes to Google, and allauth
  makes the account from the token alone. It works like `X-Referral-Code`
  ([`loyalty-referrals.md`](../loyalty-referrals.md)): the storefront keeps the
  choice and sends it with every request that can create an account. Only `1`
  refuses. With the form's field, either one refuses and there is one row. A
  request that signs in to an account that exists creates none, so it records
  nothing.
- The header is written with the account, unlike the referral, which is read on
  `user_signed_up`: the provider's token view and callback run in no transaction
  of the request (`urls._atomic`), so by that signal the account is committed.
- Like `X-Referral-Code`, the header is sent by the storefront's server, never by
  a browser: it is not in `CORS_ALLOW_HEADERS`, so a cross-origin page cannot send
  it, and it needs no proof of the edge (`X-Origin-Verify`), because it says
  nothing about who calls and can only stop mail. In allauth's own redirect flow
  the request that creates the account is the provider's callback, a navigation
  of the browser that carries no such header; the storefront does not use it.

### The unsubscribe endpoint

`POST /api/v1/emails/unsubscribe/<token>` is the RFC 8058 one-click target
named by `List-Unsubscribe` and flagged by `List-Unsubscribe-Post`.

- It records `EmailOptOut` (source `one_click`) for the token's type, or for
  every marketing type when the token carries `*`; for a type sent by topic it
  ends that topic instead (see [`topics.md`](topics.md)). It answers `200`
  with no body and is idempotent.
- A forged, tampered, expired or other-store token, an unknown type and a
  type that takes no opt-out all answer the same `400`
  (`code: unsubscribe_token_invalid`). The reason goes to the log only. A
  token minted in one store's schema is a `400` on every other host.
- No authentication and no CSRF check (a mailbox provider sends neither);
  the POST body is not read, so the `List-Unsubscribe=One-Click` form, in
  any encoding, is accepted. Throttled per client address by
  `EmailUnsubscribeThrottle` (`email_unsubscribe`, fail open).
- **A `GET` never opts anyone out.** A link scanner follows every URL in a
  mail, and some mail clients open the `List-Unsubscribe` URL with a GET, so
  it answers `302` to the storefront confirm page (`confirm_url_for_token`,
  in the store's default language: a header GET carries none) without
  reading the token. An invalid token shows on the page, from the POST's
  `400`. Throttled like the POST.
- The type-scoped POST stays type-only: the confirm page's main button and a
  mailbox provider's one-click both use it and are recorded as `one_click`.
- `POST /api/v1/emails/unsubscribe/<token>/all`
  (`EmailUnsubscribeAllView`, operation `unsubscribeFromAllMarketingEmail`) is
  the page's second button, "stop all marketing emails from the store". Same
  auth, throttle, `400 unsubscribe_token_invalid` and bodyless idempotent
  `200`; any valid token of the store will do, whatever its type. Source
  `link`. `user.services.subscription.unsubscribe_from_all_marketing` writes,
  in one transaction: `EmailOptOut("*")`; for an account (the token's `a`)
  `marketing_opted_out_at`, both through `opt_out_of_marketing`, the one writer
  (it takes the address HASH, which is all a token holds); and the end of every
  ACTIVE or PENDING topic subscription that writes to the mailbox, a guest's
  included (each row's address is hashed and compared), plus the rows the token
  names itself, whatever address they write to now: the account's (`a`) and,
  for a mail sent by topic, the mail's own (`s`). A PENDING row ends so that a
  confirmation link already sent cannot undo the refusal. The address the
  account behind those rows has today is opted out too: the request was to stop
  the store's marketing, not one address it reaches the person at.

### `EMAIL_HASH_KEY`

A required environment variable in production **and staging** (any
non-dev, non-CI deployment: the process refuses to start without it).
Development and CI get a fixed insecure key. Generate one
with `secrets.token_urlsafe(48)` and keep it with the other platform
secrets. It is separate from `SECRET_KEY` on purpose: rotating `SECRET_KEY`
must not orphan the opt-outs. Changing `EMAIL_HASH_KEY` forgets every
opt-out (the stored hashes stop matching, and outstanding unsubscribe links
stop working), so it is never rotated casually.

## Headers (`headers.py`)

`build_headers(email_type, recipient)` decides by audience, then by kind.
Only `customer` mail is list mail; `store_staff` and `platform_operator`
mail gets no list headers (`{}`). For customers:

- **Transactional**: `List-ID: <{list_id}.{store domain}>` and, when the
  store has a contact address, `List-Unsubscribe: <mailto:{contact}?subject=unsubscribe>`.
  Never `List-Unsubscribe-Post`: there is no programmatic unsubscribe for
  a receipt.
- **Marketing**: `List-Unsubscribe` with the `mailto:` form (when the store
  has a contact address) and the https unsubscribe URL,
  `List-Unsubscribe-Post: List-Unsubscribe=One-Click` and `List-ID`
  (RFC 2369, RFC 8058, Google's bulk-sender rules).
- **Transactional mail that tells of the consent to a marketing type**
  (`EmailType.unsubscribes_from` names it; `cart.reminder_consent_notice`): the
  marketing headers, whose URL opts out of the named type. `freeze` refuses a name
  that is no registered marketing type.

`build_list_unsubscribe_headers(url, *, list_id)` and
`build_transactional_list_headers(list_id=...)` live in `headers.py`, under
`build_headers`; nothing else calls them. The one-click URL is the
pipeline's own (`/api/v1/emails/unsubscribe/<token>`). The re-engagement
body links to the confirm page of the same type (`optout.confirm_url`), and
the product-alert bodies carry no unsubscribe link.

## Header safety

A subject is the only header built from data a store writes (a product or
company name). `render.clean_header_text` turns every whitespace run
(carriage return and line feed included) into one space, drops control
characters and caps the length at 200, so a name containing `\r\nBcc: x`
cannot add a header. `transport` relies on Django's own refusal as the
backstop: an address with a line break raises `BadHeaderError`. Data-derived
subject pieces reach the subject through the context builder, never by
concatenation at a call site.

## allauth mail

allauth builds each of its mails and calls
`user.adapter.UserAccountAdapter.send_mail(template_prefix, email, context)`.
The adapter looks the prefix up in `user.emails.ALLAUTH_TYPES` (a prefix it
does not know raises `KeyError`, so a mail a later allauth adds never goes
out unbranded) and queues `user.tasks.send_allauth_email_task`; the task calls
`send_email`, so the mail is rendered, headed and sent like every other. The
sending is in a task because allauth's own `send_mail` talks SMTP inside the
view, where a 421 from the mail server would fail the sign-up request; in the
task it is a retry.

The 20 types are `account.*` (thirteen), `mfa.*` (five) and `social.*` (two),
declared in `src/user/emails.py` through `_allauth_email`, which also fills the
prefix map. All are customer mail, transactional and **required**: a store
cannot switch a sign-in code, a reset link or a security notice off. Their
templates are `src/core/templates/emails/{account,mfa,social}/<name>.{html,txt}`;
the security notices share `emails/base/security_notice.{html,txt}` and the
plain-text footer `emails/base/account_message.txt`. The two sign-up
confirmations share one template pair (`email_confirmation`), which names the
account when there is one.

What crosses the queue is `AllauthMail`: the address, the language, the
account's pk and the context keys the templates read
(`ALLAUTH_CONTEXT_KEYS`), as text. The request, the account row and the
reset key are dropped; a timestamp travels as ISO text. The language is the
account's when allauth names one, else the visitor's (an unknown address, a
notice, a login code). The builder gives the storefront links allauth
resolved from `HEADLESS_FRONTEND_URLS` that language
(`localize_storefront_url`). The task's `context` is a sensitive kwarg: a
reset link or a code never reaches the failure log. An account deleted before
the task runs gets no mail.

The subject is the type's msgid, as everywhere on the pipeline, with no
store-name prefix (the `From` carries the store's name).
