# Newsletter campaigns (`newsletter`)

A store writes a campaign to the subscribers of one topic, in each language, and sends it or schedules it.
Read this before you change a campaign's content, its recipients, its sending or its results. Subscriptions,
consent and topic unsubscribe links are in [emails/topics.md](emails/topics.md).

| File | What it does |
|---|---|
| `models.py` | `NewsletterCampaign`, `CampaignRecipient` |
| `blocks.py`, `validators.py`, `editor.py`, `starts.py` | The content and its editor |
| `mail.py`, `coupons.py`, `emails.py`, `preview.py` | Rendering |
| `audience.py`, `part.py`, `forms.py`, `privacy.py` | Who gets it |
| `sending.py`, `batches.py`, `delivery.py`, `daily.py`, `tasks.py` | Sending |
| `outcomes.py`, `report.py`, `readiness.py`, `admin.py` | Bounces, results, what is missing, the admin |

Paths are under `src/newsletter/`.

## The campaign

`NewsletterCampaign` has `name` (staff only), `topic` (`PROTECT`), `status`, `content`, `created_by`, `sent_by` and
history. `subject` and `preheader` are translated.

The topic must be active and of a campaign category (`SubscriptionTopic.CAMPAIGN_CATEGORIES`), never account or
system, which are joined without asking.

STAFF write drafts. `newsletter.send_campaign` reaches ADMIN and OWNER only, because STAFF get no custom
permission (`tenant.auth_backends`).

## The content: blocks

`content` is `{"blocks": [...]}`, in the order of the mail:

```json
{"id": "k3f9", "type": "heading@1", "settings": {}, "texts": {"el": {"text": "..."}, "en": {"text": "..."}}}
```

| Type | `settings`, the same in every language | `texts`, per language |
|---|---|---|
| `heading` | | `text` |
| `text` | | `body`, rich text |
| `picture` | `image`, `width`, `height`, `url` | `alt` |
| `button` | `url` | `label` |
| `products` | `products` (up to 12, `MAX_PRODUCTS`), `per_row` (1 or 2) | |
| `coupon` | `promotion` | |
| `line` | | |

- **Every write is checked** (`NewsletterCampaign.save`, `clean_content`): an unknown type, version or key is
  refused, and the problem names its block. A missing text or choice is not, because a draft may be half
  written.
- The blocks' products are also a relation, `shown_products`, rewritten on every save. It makes a product count
  as in use, for example when a catalogue import is undone ([catalogue-files.md](catalogue-files.md)). The
  document says which products and in what order.
- A text follows the [rich-text policy](rich-text.md), is stored as a `RichTextField` stores it, and has two
  more rules (`validators.py`): no embedded video or sound, which no mail program plays, and alternative text
  on every image.
- A picture is a file in the store's media storage, measured when saved. SVG is refused: many mail programs
  do not show it.
- **A type that changes shape gets a new version and a data migration.** A new type needs an entry in `TYPES`,
  a reader in `newsletter.mail`, an HTML and a text template in
  `src/core/templates/emails/newsletter/blocks/`, and a form in `editor.py`.
- These are not the page builder's blocks, which the storefront owns and draws as Vue components.

## The mail (`newsletter.campaign`)

A marketing email with basis consent, sent by topic, behind `FeatureGate("newsletter")`. Its subject is the
campaign's. Whoever sends it names the recipients, each with the subscription the mail is for.

`mail.campaign_context` reads the content when the mail is rendered:

| Part | Rule |
|---|---|
| Texts | In the recipient's language. A campaign is written in a language when it has a subject there and every text of every block, else it raises `CampaignTextMissing`. Another language's text is never put in its place |
| Products | Active and not deleted, in stock or not, in block order, with the photo every email uses (`product.email_photos`), today's `effective_price` and the date it was read. A price that changes before the send is the new one. Price per unit where there is one ([price-per-unit.md](price-per-unit.md)) |
| Old price | `prior_price`, only when a reduction may be announced ([product-pricing.md](product-pricing.md)) |
| Coupon | Name, code, last day, its conditions in one line and a link to the offers page. Only a code any shopper may be told of (`Promotion.objects.with_public_code`), and none while offers are off. Never a price: a code open to everybody is a price reduction under art. 6a of Directive 98/6/EC |
| Pictures | Through the media service as JPEG at twice the shown width |
| Links | A relative link or image of the body becomes absolute on the store's domain |
| Footer | Why the person gets it, the store's legal identity (`tenant.legal_identity`), its contact address and **Unsubscribe**, which opens the storefront's confirm page (Law 3471/2006 art. 11(4)). The headers carry the one-click unsubscribe (RFC 8058) |

A link to one of the store's own hosts (texts, pictures, products, buttons) gets
`utm_source=newsletter&utm_medium=email&utm_campaign=<id>-<slug of the name>`, which order attribution records
([creation records](order/creation-records.md) §3.4). The link is the same for every recipient, carries nothing
personal, and no open or click is tracked.

- **A batch reads once** (`mail.one_batch`): what a campaign holds is read once per language, so only the
  unsubscribe link differs. A price that changes while a batch is built shows from the next one. A coupon that
  stopped by then stops the batch, and the campaign is paused before anybody is mailed.
- `emails.render` draws the preview, the test and the mail. There is no archive page.
- **Layout:** tables with inline sizes and spacing, for Outlook on Windows and programs that drop the
  `<style>` block. Text colours are in the `<style>` block of `campaign.html`, so the dark rules can change them,
  and come from the store's theme. A button is a table cell with its own colour, because Word ignores a
  link's padding. Two products in a row stay two on a phone.
- The text part has a template per block and keeps each link's address
  (`core.utils.html_text.text_with_links`).
- The preview on the Emails page renders a made-up campaign with the store's newest products.

## Who gets it

`audience.py` applies the rule of [emails/topics.md](emails/topics.md), "A campaign may be mailed only", and
nothing else. It is applied at Send, before each batch is built and again right before its request.

### A part of the topic

A store can narrow the topic with conditions on the campaign's page (`forms.py`), stored in
`NewsletterCampaign.part` (`part.py`). They are joined with "and", and never reach beyond the topic's readers.
`{}` is the whole topic.

| Key | Who meets it |
|---|---|
| `language` | Reads this language: the subscription's own, else the account's, else the store's |
| `bought` | Has, or has never, bought |
| `last_from`, `last_before` | Last purchase on this day or later, or before this day, in the store's time |
| `category` | Bought from this category or one below it, by the category each product is in now; a line refunded in full does not count |

Rules:

- **A purchase** is `OrderQuerySet.purchased`: paid or handed over, and neither canceled nor given back. A
  wholesale order counts.
- **Whose it is** goes by mailbox (`core.utils.email.AsciiLower`): the address on the order or its account's.
  So a guest who opened an account later is one customer.
- An address on two rows is one reader, by the account's row, whose language counts.
- Every write is checked against the schema: no other key, no free query. "Never bought" with a last purchase
  or a category is refused, and `last_from` must be earlier than `last_before`.
- The page and the Send page count each condition alone and together. Send, or a schedule's start, reads them
  again; after that the list is fixed.
- A condition nobody meets, conditions nobody meets together, and a deleted category block the send
  (`readiness`). A deleted category stays on the campaign, named as such, because dropping it silently would
  send to more people.

### Who is never chosen by their purchases

A person meets no condition on purchases, "never bought" included, if any of these holds:

- they objected to being chosen by their purchases (`NEWSLETTER_BY_PURCHASES`);
- they refused marketing they did not consent to (`MARKETING_WITHOUT_CONSENT`: the box at checkout or sign-up);
- they stopped all marketing (`EVERY_MARKETING_TYPE`) and subscribed to the newsletter again since, unless they
  turned purchase-based selection back on in their email preferences.

This is art. 21(2) and (3) of the GDPR: the choosing ends with the marketing it serves. They still get what
goes to the whole topic or by language.

- Staff can record `NEWSLETTER_BY_PURCHASES` on the customer's page (`UserAdmin`) or the subscriber's page
  (`UserSubscriptionAdmin`) without ending the newsletter.
- A customer switches it in `GET`/`PATCH /api/v1/user/email-preferences`.
- A refusal after Send holds for whoever still waits (`audience.check`).

### Privacy

- The basis is the store's legitimate interest (GDPR recital 47), because consent to a newsletter did not ask
  for this. The right to object is art. 21(2), and an unsubscribe ends it.
- The privacy policy says so, gives the right a paragraph of its own (art. 21(4)) and names every condition
  (`page_config.legal_texts.PRIVACY_NEWSLETTER_CHOICE`). **A new key needs a new revision.**
- The data export names the conditions a person was chosen by (`newsletter.privacy`).
- A category that reveals what art. 9 protects (health, sex life, religion, politics and the rest) would need
  explicit consent. The field says not to choose one, and nothing stops it.

The buyers are read with two plain queries per condition and joined in Python. One query with an `OR` passes
the 30 s limit on a large store.

## The list and the statuses

`CampaignRecipient` is written once, at Send: one row per mailbox (unique on campaign and address hash; the
account's row wins over a guest's), with the subscriber's language, or the store's main one where the
campaign has no text. It holds a hash, never an address. Its `uuid` is also the uuid of its `EmailLog` row, so
a provider's event finds it.

`sending.py` is the only writer of a campaign's status:

| From | To | By |
|---|---|---|
| `DRAFT` | `SENDING` | Send. Refused when the campaign changed since it was confirmed, something is missing, the store cannot send, another campaign is being sent, or the topic has no readers |
| `DRAFT` | `SCHEDULED` | Schedule. Refused as Send is, except for another campaign being sent, and for a time less than 5 minutes ahead |
| `SCHEDULED` | `DRAFT` | Back to draft, or a start that failed (`NotStartedReason`) |
| `SCHEDULED` | `SENDING` | Its time (`start_scheduled`) |
| `SENDING` | `PAUSED` | Pause, or a `PauseReason` |
| `PAUSED` | `SENDING` | Continue only |
| `SENDING`, `PAUSED` | `CANCELLED` | Cancel |
| `SENDING` | `SENT` | The last recipient is settled |

One campaign per store is `SENDING` (a constraint). `step` names the run that is next, so a copy of an earlier
one does nothing.

### Schedules

- The time is typed and shown in the store's time (`settings.TIME_ZONE`) and stored as a moment. A time the
  clocks skip in March, or have twice in October, is refused.
- A scheduled campaign is read-only; **Back to draft** opens it. Subscribers, prices and stock are read when it
  is sent.
- `tasks.queue_due_campaigns` queues the start each minute until it is done, and everything Send asks is asked
  again. Two starts send once, because each reads the row under its lock.
- It may start up to an hour late (`STARTS_WITHIN`): a deploy, or another campaign still being sent. After
  that it is not sent, because "only today" may no longer hold.
- A failure puts it back to draft with its reason, tells the store (`team.campaign_not_started`, and a
  dashboard alert until somebody edits, sends or schedules it) and mails nobody.
- The daily limit holds as after Send. The Send page lists the campaigns in the way and how many days each
  takes.
- Pause is for a started campaign. A paused one is not in the way of a scheduled one, but Continue is refused
  while that one is being sent.

## Sending

`tasks.send_campaign_batch` (`delivery.py`) sends one batch and queues the next two seconds later. One run:

1. Holds the store's sender lock.
2. Reads what could stop the campaign (`sending.obstacle`).
3. Builds the mails and reads the consents again.
4. Marks the batch as leaving, under the campaign's lock, which Pause and Cancel take too.
5. Posts it (`emails.send.send_batch`): up to 100 messages in one Resend request, or one per run over SMTP
   (staging).

### Recipient states

| State | Means |
|---|---|
| `PENDING`, no `batch` | Waits |
| `PENDING`, `batch` | In the batch being sent; every request for it was refused, so it has not gone out |
| `PENDING`, `attempted_at` | Uncertain: it was in a request whose answer is not known |
| `SENT` | The provider took it |
| `SKIPPED` | Not mailed, with `skip_reason` |
| `FAILED` | The provider refused this message |
| `UNKNOWN` | Nobody can say whether it went out; never sent again |
| `BOUNCED`, `COMPLAINED` | Reported by the provider after it took the mail |

### Nobody gets two

A batch's number is saved before its request and is part of the idempotency key (`batches.py`).

- A batch whose answer was lost is sent again under the same key only.
- If the provider takes the repeat, the first request never arrived, so whoever the repeat left out (they
  unsubscribed meanwhile) got nothing.
- If it says the key was used, an earlier one went out: whoever was in all of them got it, and one an earlier
  repeat left out is `UNKNOWN`.
- After 23 hours the provider may have forgotten the key, and the batch is `UNKNOWN`.
- A batch whose every request was refused reached nobody and goes on under a new number and key.
- A request refused as invalid is split into batches of one, so only the bad message fails.

### What an answer does

| Answer | Effect |
|---|---|
| Accepted | Recipients `SENT`; next batch in 2 s |
| "This key was used" | The earlier request went out: `SENT` |
| None, a 5xx, or "still in progress" | Uncertain; the same batch and key again in a minute, for up to 23 hours. Over SMTP, which has no key: `UNKNOWN` at once |
| 429, too many requests | The same batch again in a minute |
| 429, the day's quota | The same batch after the next 10:00 |
| 429, the month's quota | `PAUSED` |
| 401, 403, no key | `PAUSED`, and an error in our log: we fix it |
| 400, 422 | Split. A single refused message is `FAILED`, and every tenth one pauses the campaign |

A mail that cannot be built pauses the campaign before any request.

### What keeps it going

`queue_due_campaigns` runs in every store each minute and queues a run that is a minute late: the next day's,
one after a fault, and one whose message or worker was lost. It reaches suspended stores too, where a run only
pauses the campaign.

### The daily limit

The store setting `NEWSLETTER_DAILY_LIMIT` (default 50, `0` for none; `daily.py`), because Resend's free plan
sends 100 emails a day, order mail included.

- The day's count starts at the earlier of the store's midnight and UTC's (Resend's), so neither passes the
  limit.
- The rest goes on at the next 10:00 of the store that has room, and the campaign's page says so
  (`daily.waits_until`).
- A mail counts on the day of the last request it was in. A lost batch from an earlier day would count again,
  so its repeat waits for a day with room for all of it, or ends `UNKNOWN` after 23 hours.

### Sender and notices

- **From** is `Tenant.newsletter_from_email`, on the domain of `from_email`, else `from_email`
  (`emails.sender.from_address_of`). **A store without a verified domain of its own cannot send**, because one
  store's complaints from a shared address would hurt every store's order mail.
- The store is told (`team.campaign_paused`) when anything but its own team paused a campaign, with the
  reason and what to do.
- A recipient whose account changed its address is mailed at the new one, unless that mailbox is in the
  campaign already.

## Bounces and complaints

A permanent bounce marks the subscription `BOUNCED`; a complaint ends it. Both apply also when the answer to
the request was lost: while the batch is uncertain, after Cancel and once it is `UNKNOWN`
(`EmailType.on_refusal`, `may_have_left`).

The campaign pauses when more than 4% of at least 100 sent mails bounced, or from the second complaint on
while complaints are over 0.08%, because Resend may close an account above either
([acceptable use](https://resend.com/legal/acceptable-use)). It is judged again when a batch settles that was
reported on before its answer.

## Results

`report.py` feeds the campaign's page and the list:

| Number | Read from |
|---|---|
| Sent | The provider took it, bounced and complained included, and one whose answer was lost that the provider says arrived |
| Delivered | `CampaignRecipient.delivered_at`, from `email.delivered` (`EmailType.on_delivered`). Over SMTP there is none. "-", as Unsubscribed, for a campaign whose `counts_results` is off |
| Unsubscribed | `unsubscribed_at` (`EmailType.on_unsubscribe`): this mail's own link or one-click header, "stop all" from it included. Leaving another way is not counted |
| Orders and their products' value | `OrderQuerySet.purchased().from_campaign(id)`: orders whose recorded visit came from its links, paid or handed over and not undone. The value is their goods' `OrderVatLine` rows: with VAT, after discounts, no shipping; part refunds are not taken off |

Two queries, whatever the number of recipients, and nothing is cached. The orders are a lower bound: the
storefront keeps the visit's source for the tab's session only, and a tag can be typed by hand.

**No opens, no clicks are tracked.** An open pixel or a per-reader link reads from the reader's device and
needs their prior consent, which a newsletter subscription is not: law 3471/2006 art. 4(5), EDPB Guidelines
2/2023 (pixels in emails and tracked links) and the French CNIL's recommendation on email tracking. The
`utm_*` tags are the same for every recipient and reach us only inside an order the shopper places.

Recipients are kept for `EMAIL_LOG_RETENTION_DAYS` after the campaign ended
(`purge_expired_campaign_recipients`). Their totals are written on the campaign first (`totals`), and the
privacy policy's `email-log` block says so.

## The store admin

Customers, then Newsletter, then Campaigns (`admin.py`), shown with the store's newsletter feature.

- **Send** (`newsletter.send_campaign`) opens a page with how many get it per language, over how many days and
  what is missing. A second click starts it. The page carries the campaign's `updated_at`, so one edited since
  is refused, also with a date that is not valid.
- The same page has **Schedule the sending**. **Back to draft** undoes it. **Pause**, **Continue** and **Cancel**
  act between two batches. **Duplicate** makes a new draft.
- A campaign past draft is read-only and cannot be deleted. Its page shows what it brought; the orders and the
  order list link (filter **Newsletter campaign**) show to whoever may see orders.
- The list shows date, sent, delivered and orders; a topic's page shows its last campaign.
- **Missing things** (`readiness`): a text in the store's main language; (a warning) a text in another language
  subscribers read; an empty block; a coupon that is off, used up or does not last to the last day of sending;
  incomplete legal details; no sending domain of the store's own; a product not for sale or sold out; a
  message over 102 KB, where Gmail cuts it.
- **Preview and test** (`newsletter.preview`) renders the saved campaign per language, HTML or text. **Send
  test** goes only to the signed-in person's address, is marked a test in the email log and counts towards
  the hourly test allowance.
- **The block editor** (`editor.py`, `src/static/admin/js/newsletter_blocks.js`): one card per block with the
  fields of the page's language tab. The page posts the cards in order and keeps other languages. Blocks move
  by Up, Down, Remove or dragging. The preview beside them draws unsaved content (`draft_preview_view`).
  A page opened before somebody else's save is refused (`content-seen`), because its blocks would replace
  theirs. A picture whose file is gone blocks the send, not a copy.
- **Start from** (`starts.py`) on a new campaign: news, new products or an offer, with short texts written.
