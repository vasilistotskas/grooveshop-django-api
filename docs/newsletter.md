# Newsletter campaigns (`newsletter`)

What a store writes to the confirmed subscribers of one topic. The store
writes it in each language. The states of a campaign and of its recipients are
built (below); nothing starts them yet. The model and the mail are
in `src/newsletter/`; subscriptions, consent and topic unsubscribe links are in
[`docs/emails/topics.md`](emails/topics.md).

**Rolling back.** A link in a mail already sent is answered by the running
release. Rolling the API back to one that does not know `newsletter.campaign`
answers those links `400`, so a release that has sent campaigns is fixed
forward.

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
  recipient; nothing personal is in it, and no open or click is tracked.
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

**The list** (`CampaignRecipient`) is written once, at Send: one row per mailbox
(unique on campaign and address hash; the account's row where a guest's names
the same mailbox), with the language the subscriber reads, or the store's main
one where the campaign has no text in it. It holds a hash, never an address.
Its `uuid` is also the uuid of the `EmailLog` row of its mail, so a provider's
event finds it.

**The campaign** (`src/newsletter/sending.py`, the one writer of its status):

| From | To | By |
|---|---|---|
| `DRAFT` | `SENDING` | Send: refused when the campaign changed since it was confirmed, something is missing, the store cannot send, another campaign is being sent, or the topic has no readers |
| `SENDING` | `PAUSED` | Pause, or a `PauseReason` |
| `PAUSED` | `SENDING` | Continue, only: nothing that paused a campaign starts it again by itself |
| `SENDING`, `PAUSED` | `CANCELLED` | Cancel |
| `SENDING` | `SENT` | the last recipient is settled |

One campaign per store is `SENDING` (a constraint). `step` names the run that is
next, so a copy of an earlier one does nothing.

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
unsubscribed meanwhile) got nothing; when it says the key was used, the first
went out, with them. After 23 hours the provider may have forgotten the key and
the batch is `UNKNOWN`. A batch whose every request was refused has reached
nobody and goes on under a new number and key. A request refused as invalid is split into batches of
one message, so only the bad one fails.

A recipient whose account changed its address is mailed at the new one, unless
that mailbox is in the campaign already.

**What comes back** (`src/newsletter/outcomes.py`, `EmailType.on_refusal`). A
permanent bounce marks the subscription `BOUNCED`, a complaint ends it, also
when the answer to the request was lost: while the batch is uncertain, after
Cancel, and once it is `UNKNOWN` (`EmailType.may_have_left`). The
campaign pauses when over 4% of at least 100 sent mails bounced, or from the
second complaint on while complaints are over 0.08%: Resend may close an account
above either (https://resend.com/legal/acceptable-use).

**Kept for** `EMAIL_LOG_RETENTION_DAYS` after the campaign ended
(`newsletter.tasks.purge_expired_campaign_recipients`); how many ended in each way
is written on the campaign first (`totals`). The privacy policy's `email-log`
block says so.

## The store admin

**Customers → Newsletter → Campaigns** (`src/newsletter/admin.py`), shown with
the store's newsletter feature. STAFF write drafts, their product lines
included, and send themselves a test.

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
