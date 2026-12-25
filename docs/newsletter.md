# Newsletter campaigns (`newsletter`)

What a store writes to the subscribers of one topic. The store
writes it in each language and somebody presses Send, or picks the time it starts by itself. The model and the mail are
in `src/newsletter/`; subscriptions, consent and topic unsubscribe links are in
[`docs/emails/topics.md`](emails/topics.md).

**Rolling back.** A link in a mail already sent is answered by the running
release. Rolling the API back to one that does not know `newsletter.campaign`
answers those links `400`, so a release that has sent campaigns is fixed
forward.

A release that does not know `NewsletterCampaign.part` sends a campaign to its whole
topic. Before rolling back past it, put the scheduled campaigns that have conditions
back to draft, and send none of them until the newer release runs again. The same holds
while the release that adds it rolls out: until its last older pod is gone, no campaign
with conditions is sent or due.

## Models

`NewsletterCampaign` (`src/newsletter/models.py`): `name` (staff only),
`topic` (`PROTECT`; an active topic of a campaign category,
`SubscriptionTopic.CAMPAIGN_CATEGORIES`, never account or system, which are
joined without asking), `status`, `button_url`, `created_by`, `sent_by`, with
history. Translated: `subject`, `preheader`, `body` (rich text) and
`button_label`. `CampaignProduct` names up to `MAX_PRODUCTS` products, in
order.

The body obeys the rich-text policy ([`rich-text.md`](rich-text.md)) and two
rules of its own (`src/newsletter/validators.py`), checked on every save: no
embedded video or sound (no mail program plays one), and every image has
alternative text.

STAFF write drafts; `newsletter.send_campaign` reaches ADMIN and OWNER only, by
the role rules (`tenant.auth_backends`: STAFF get no custom permission).

## The mail (`newsletter.campaign`)

Marketing, basis consent, sent by topic, behind `FeatureGate("newsletter")`.
Its subject is the campaign's own. Its recipients are named by whoever sends
it, each with the subscription the mail is for, so the type's own resolver
answers none.

`newsletter.mail.campaign_context` reads it when it is rendered:

- **Text** in the recipient's language. A campaign with no subject, or no body
  that shows something, in it raises `CampaignTextMissing`: another language's text is never put in its
  place. Which language a recipient gets is the sender's choice.
- **Products**, in the campaign's order: the active ones that are not deleted,
  in stock or not, with the thumbnail every email uses
  (`product.email_photos`), the price of now (`effective_price`) and the date
  it was read. The old price is `prior_price`, shown only when a reduction may
  be announced ([`product-pricing.md`](product-pricing.md)).
- **Links.** A relative link or image of the body becomes absolute on the
  store's domain. A link to one of the store's own hosts (body, products,
  button) gets `utm_source=newsletter&utm_medium=email&utm_campaign=<id>-<slug
  of the name>`, which order attribution records
  ([`docs/order/creation-records.md`](order/creation-records.md) §3.4). The link is the same for every
  recipient; nothing personal is in it, and no open or click is tracked ("What it
  brought", below).
- **Footer.** Why the person gets it (the topic and the store), the store's
  legal identity (`tenant.legal_identity`), its contact address and
  **Unsubscribe**, which opens the storefront's confirm page (Law 3471/2006
  art. 11(4)). The headers carry the one-click unsubscribe (RFC 8058).

The text part is built from the body with each link's address kept
(`core.utils.html_text.text_with_links`).

The preview on the Emails page renders a made-up campaign showing the store's
newest products.

## Sending: recipients, batches and states

**Who gets it** (`src/newsletter/audience.py`): the rule of
[`docs/emails/topics.md`](emails/topics.md), "A campaign may be mailed only", and
nothing else. It is applied when somebody presses Send, before a batch is built
and again right before its request.

**A part of the topic** (`NewsletterCampaign.part`; `src/newsletter/part.py` is its
schema, `audience.audience_of` who meets it). Conditions a store picks on the
campaign's page (`src/newsletter/forms.py`), joined with "and", always among the
readers above and never beyond them. `{}` is the whole topic.

| Key | Who meets it |
|---|---|
| `language` | reads this language: the subscription's own, else the account's, else the store's |
| `bought` | has, or has never, bought |
| `last_from`, `last_before` | the last purchase was on this day or later, or before this day, in the store's time |
| `category` | bought from this category or one below it, by the category each product is in now; a line refunded in full does not count |

- *A purchase* is `OrderQuerySet.purchased`: paid or handed over, and neither
  canceled nor given back. A wholesale order is one too.
- *Whose it is* goes by mailbox (`core.utils.email.AsciiLower`): the address written
  on the order, or its account's. A guest who opened an account later is one
  customer, and so is one who wrote another address on an order.
- *An address on two rows* is one reader, by the account's row, whose language counts.
- *Whoever refused marketing they did not consent to* (`MARKETING_WITHOUT_CONSENT`:
  the box at the checkout or the sign-up), or all marketing (`EVERY_MARKETING_TYPE`)
  and subscribed to the newsletter again since, meets no condition on purchases, "never
  bought" included: article 21(2) and (3) of the GDPR end the choosing with the
  marketing it is for. They still get what goes to the whole topic or by language. A
  refusal after Send holds for whoever still waits (`audience.check`).
- *Every write* is checked against the schema (`NewsletterCampaign.save`): no other
  key, no free query. "Never bought" beside a last purchase or a category is refused.
- *When.* The page and the Send page count each condition alone and all together, and
  Send or a schedule's start reads them again. After that the list is fixed: whoever
  buys while the campaign goes out still gets it.
- *What blocks a send* (`newsletter.readiness`): a condition nobody meets, conditions
  nobody meets together, and a category that was deleted. A deleted one stays on the
  campaign, named as such, until somebody changes it: dropping it unseen would send
  the campaign to more people.
- *Privacy.* The basis is the store's legitimate interest (GDPR recital 47), since the
  consent to a newsletter was not asked for this, with the right to object of article
  21(2); an unsubscribe ends it. The privacy policy says so, the right in a paragraph of
  its own (article 21(4)), and names every condition
  (`page_config.legal_texts.PRIVACY_NEWSLETTER_CHOICE`, revision 15): a new key needs a
  new revision. The data export names the conditions a person was chosen by
  (`newsletter.privacy`). A category that reveals what article 9 protects (health, sex
  life, religion, politics and the rest) would need explicit consent: the field says not
  to choose one, and nothing stops it.
- *Cost.* The buyers are read in two plain queries for each condition and joined with the
  readers in Python. As one query with an OR it passed the 30 s limit at 20,000 readers
  and 200,000 orders.

**The list** (`CampaignRecipient`) is written once, at Send: one row per mailbox
(unique on campaign and address hash; the account's row where a guest's names
the same mailbox), with the language the subscriber reads, or the store's main
one where the campaign has no text in it. It holds a hash, never an address.
Its `uuid` is also the uuid of the `EmailLog` row of its mail, so a provider's
event finds it.

**The campaign** (`src/newsletter/sending.py`, the one writer of its status):

| From | To | By |
|---|---|---|
| `DRAFT` | `SENDING` | Send: refused when the campaign changed since it was confirmed, something is missing (a condition nobody meets included), the store cannot send, another campaign is being sent, or the topic has no readers |
| `DRAFT` | `SCHEDULED` | Schedule: refused as Send is, but for another campaign being sent, and for a time less than 5 minutes ahead |
| `SCHEDULED` | `DRAFT` | Back to draft, or a start that failed (`NotStartedReason`) |
| `SCHEDULED` | `SENDING` | its time (`start_scheduled`) |
| `SENDING` | `PAUSED` | Pause, or a `PauseReason` |
| `PAUSED` | `SENDING` | Continue, only: nothing that paused a campaign starts it again by itself |
| `SENDING`, `PAUSED` | `CANCELLED` | Cancel |
| `SENDING` | `SENT` | the last recipient is settled |

One campaign per store is `SENDING` (a constraint). `step` names the run that is
next, so a copy of an earlier one does nothing.

**A schedule** (`sending.schedule`, `sending.start_scheduled`).

- *Time.* Typed and shown in the store's time, `settings.TIME_ZONE`: there is no
  time zone per store. Stored as a moment, so 10:00 is 10:00 on either side of a
  clock change. A time the clocks skip in March, or have twice in October, is
  refused.
- *Editing.* A scheduled campaign is read-only, as one being sent: it goes out as it
  was confirmed. **Back to draft** opens it again. What it shows is read when it
  is sent: the subscribers, prices and stock of then.
- *The start.* `newsletter.tasks.queue_due_campaigns` queues it each minute until it
  is done. Everything Send asks is asked again. Two starts send it once: each reads
  the row under its lock.
- *Late.* It may start up to an hour late (`STARTS_WITHIN`): a deploy, or another
  campaign that is still being sent, which it waits for. After that it is not sent:
  "only today" may no longer hold.
- *What fails* puts it back to draft with its reason, tells the store
  (`team.campaign_not_started`, and an alert on the dashboard until somebody edits,
  sends or schedules it) and mails nobody.
- *The daily limit* holds as after Send: what is left goes on after the next 10:00. The
  Send page lists the campaigns in the way and on how many days each goes out.
- *Pause* is for a campaign that has started. A paused one is not in the way of a
  scheduled one; Continue is refused while that is being sent.

**A recipient**:

| State | Means |
|---|---|
| `PENDING`, no `batch` | waits |
| `PENDING`, `batch` | in the batch being sent; every request for it so far was refused, so it has not gone out |
| `PENDING`, `attempted_at` | uncertain: it was in a request whose answer is not known |
| `SENT` | the provider took it |
| `SKIPPED` | not mailed, with `skip_reason` |
| `FAILED` | the provider refused this message |
| `UNKNOWN` | nobody can say whether it went out; never sent again |
| `BOUNCED`, `COMPLAINED` | the provider reported it after it took the mail |

**Nobody gets two** (`src/newsletter/batches.py`). A batch's number is saved
before its request and is part of the idempotency key. A batch whose answer was
lost is sent again under the same key only. When the provider takes the repeat,
the first request never arrived, so whoever was left out of the repeat (they
unsubscribed meanwhile) got nothing; when it says the key was used, an earlier
one went out: whoever was in all of them got it, and one that an earlier repeat
left out is `UNKNOWN`. After 23 hours the provider may have forgotten the key and
the batch is `UNKNOWN`. A batch whose every request was refused has reached
nobody and goes on under a new number and key. A request refused as invalid is split into batches of
one message, so only the bad one fails.

**One run** (`src/newsletter/delivery.py`, `newsletter.tasks.send_campaign_batch`)
sends one batch and queues the next, two seconds later. It holds the store's
sender lock, reads what could stop the campaign (`sending.obstacle`), builds the
mails, reads the consents again, marks the batch as leaving under the campaign's
lock (which Pause and Cancel take too) and posts the batch (`emails.send.send_batch`: up to 100 messages in one Resend
request; over SMTP, on staging, one message for each run). The answer decides:

| Answer | What happens |
|---|---|
| Accepted | recipients `SENT`; the next batch in 2 s |
| "This key was used" | the earlier request went out: `SENT` |
| None, a 5xx, or "still in progress" | uncertain; the same batch and key again in a minute or two, for up to 23 hours. Over SMTP, which has no key: `UNKNOWN` at once |
| 429, too many requests | the same batch again in a minute or two |
| 429, the day's quota | the same batch after the next 10:00 |
| 429, the month's quota | `PAUSED` |
| 401, 403, no key | `PAUSED`, and an error in our log: we put it right |
| 400, 422 | split; a single message refused is `FAILED`, and every tenth one pauses the campaign |

A mail that cannot be built pauses the campaign before any request.

**What keeps it going.** `newsletter.tasks.queue_due_campaigns` runs in every
store each minute and queues a run that is a minute late: the next day's, one
after a fault, and one whose message or worker was lost (a deploy). It reaches
suspended stores too, where a run only pauses the campaign.

**The daily limit** (`src/newsletter/daily.py`, store setting
`NEWSLETTER_DAILY_LIMIT`, default 50, `0` for none). Resend's free plan sends 100
emails a day, order mail included. The count of a day starts at the earlier of
the store's midnight and UTC's, which is Resend's, so neither day passes the
limit. The rest goes on after the next 10:00 of the store, and the campaign's page
says so with the time (`daily.waits_until`). A mail counts on the day
of the last request it was in (`attempted_at`). A batch whose answer
was lost on an earlier day would count again today, so its repeat waits for a day with
room for all of it, or ends `UNKNOWN` after its 23 hours.

**From** is `Tenant.newsletter_from_email`, on the domain of `from_email`, or
`from_email` when it is empty (`emails.sender.from_address_of`). A store without a
verified domain of its own cannot send: from the platform's shared address, one
store's complaints would hurt every store's order mail.

**The store is told** (`team.campaign_paused`) when anything but its own team
paused a campaign, with the reason and what to do.

A recipient whose account changed its address is mailed at the new one, unless
that mailbox is in the campaign already.

**What comes back** (`src/newsletter/outcomes.py`, `EmailType.on_refusal`). A
permanent bounce marks the subscription `BOUNCED`, a complaint ends it, also
when the answer to the request was lost: while the batch is uncertain, after
Cancel, and once it is `UNKNOWN` (`EmailType.may_have_left`). The
campaign pauses when over 4% of at least 100 sent mails bounced, or from the
second complaint on while complaints are over 0.08%, judged again when a batch settles
that was reported on before its answer: Resend may close an account
above either (https://resend.com/legal/acceptable-use).

**What it brought** (`src/newsletter/report.py`), on the campaign's page and, in short,
in the list:

| Number | Read from |
|---|---|
| Sent | the provider took it, bounced and complained ones included; also one whose answer was lost and that the provider says arrived |
| Delivered | `CampaignRecipient.delivered_at`: the provider's `email.delivered` (`EmailType.on_delivered`). Over SMTP there is none. "-", as Unsubscribed, for a campaign started before we recorded them (`NewsletterCampaign.counts_results`) |
| Unsubscribed | `CampaignRecipient.unsubscribed_at`: this mail's own link or one-click header, "stop all" from it included (`EmailType.on_unsubscribe`; the token names its mail, `m`). Who leaves another way is not counted |
| Orders, and the value of their products | `OrderQuerySet.purchased().from_campaign(id)`: orders whose recorded visit came from its links, paid or handed over and not undone since. The value is their goods' `OrderVatLine` rows: with VAT, after discounts, no shipping; a part refund is not taken off |

Two queries, for one recipient or thousands, and nothing is cached: a number is what it is
now, beside the buttons that change it. The orders are a lower bound: the storefront
keeps the visit's source for the tab's session only
([`docs/order/creation-records.md`](order/creation-records.md) §3.4), and a tag can be typed
by hand.

**No opens, no clicks.** A pixel that reports an open, and a link of each reader's own,
read from the reader's device and need their prior consent, which a subscription to a
newsletter is not: law 3471/2006 art. 4(5) («επιτρέπεται μόνο αν ο συγκεκριμένος
συνδρομητής ή χρήστης έχει δώσει τη συγκατάθεσή του»), EDPB Guidelines 2/2023 v2
(§48 pixels in emails, §49-52 tracked links), and the French CNIL's recommendation of 12 March
2026, which names open rates for measuring campaigns. The `utm_*` tags are the same for
every recipient, count nobody's click, and reach us only inside an order the shopper
places, as the tags of any other link do.

**Kept for** `EMAIL_LOG_RETENTION_DAYS` after the campaign ended
(`newsletter.tasks.purge_expired_campaign_recipients`); how many ended in each way
is written on the campaign first (`totals`). The privacy policy's `email-log`
block says so.

## The store admin

**Customers → Newsletter → Campaigns** (`src/newsletter/admin.py`), shown with
the store's newsletter feature. STAFF write drafts, their product lines
included, and send themselves a test.

- **Send** (`newsletter.send_campaign`: ADMIN and OWNER) opens a page with how
  many get it in each language, over how many days, and what is missing; a second
  click starts it. It carries the campaign's `updated_at`, so one edited since is
  refused, also with a date that is not valid. A topic's subscribers are read once for
  the page, however many campaigns are scheduled. The same page has **Schedule the sending**; **Back to draft** undoes it.
  **Pause**, **Continue** and **Cancel** act between two batches;
  **Duplicate** makes a new draft.
- A campaign that left the draft is read-only and cannot be deleted; its page
  shows what it brought. The orders, and their link to the order list (its
  **Newsletter campaign** filter), are shown to whoever may see orders.
- The list shows the date, sent, delivered and orders of each; a topic's page its last
  campaign.
- **The page** lists what is missing (`newsletter.readiness`): no subject and
  body in the store's main language, or (a warning: those readers get the main
  language) in another that subscribers read, incomplete legal details, no sending domain of the store's own, a product
  that is not for sale or is sold out, and a message over 102 KB (Gmail cuts it
  there).
- **Preview and test** (`newsletter.preview`) renders the SAVED campaign in
  each language, as HTML or text. **Send test** goes to the signed-in person's
  own address only, is marked as a test in the email log and counts towards the
  hourly allowance of test sends.
- A campaign takes at most `MAX_PRODUCTS` products, counted over the whole
  submitted list, so one can be swapped for another in one save.
