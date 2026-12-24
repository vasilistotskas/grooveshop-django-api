# Newsletter campaigns (`newsletter`)

What a store writes to the confirmed subscribers of one topic. The store
writes it in each language; nothing sends it yet. The model and the mail are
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
joined without asking), `status` (`DRAFT`), `button_url`, `created_by`, with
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

## The store admin

**Customers → Newsletter → Campaigns** (`src/newsletter/admin.py`), shown with
the store's newsletter feature. STAFF write drafts, their product lines
included, and send themselves a test.

- **The page** lists what is missing (`newsletter.readiness`): no subject and
  body in the store's main language or in one that confirmed subscribers read,
  incomplete legal details, no sending domain of the store's own, a product
  that is not for sale or is sold out, and a message over 102 KB (Gmail cuts it
  there).
- **Preview and test** (`newsletter.preview`) renders the SAVED campaign in
  each language, as HTML or text. **Send test** goes to the signed-in person's
  own address only, is marked as a test in the email log and counts towards the
  hourly allowance of test sends.
- A campaign takes at most `MAX_PRODUCTS` products, counted over the whole
  submitted list, so one can be swapped for another in one save.
