# Order system: emails and live notifications

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 6. Email + WS notification graph

### 6.1 Email triggers

| Event | Email task | Trigger | Idempotency flag |
|---|---|---|---|
| Order confirmed (see below) | `send_order_confirmation_email` and the staff `send_admin_new_order_email` | `order_confirmed` signal (`handle_order_confirmed`) | `Order.confirmed_at`, claimed once (and `confirmation_email_sent` in the task) |
| Card order created, payment still due | — | nothing until the payment settles | n/a |
| Card payment failed | — | nothing is sent: the failure is recorded (`FAILED`, a history row) | n/a |
| Status changed → DELIVERED / CANCELED / COMPLETED / REFUNDED / RETURNED | `send_order_status_update_email` | `order_status_changed` signal | `status_update_email_sent_<status>` |
| Status changed → PENDING / PROCESSING | — | (internal milestones — never a customer email) | n/a |
| Order genuinely SHIPPED (status SHIPPED **and** tracking present) | `send_shipping_notification_email` | `order_status_changed`→SHIPPED **or** `order_shipment_dispatched`, whichever completes both conditions; until then the admin says that the customer has not been told (`shipped_email_waits`: a message when the order is marked as shipped, a notice on its page) | `shipping_notification_email_sent` |
| Refund (in-app, staff action or webhook): one per refund | `send_refund_confirmation_email(refund_id)` | `order_refunded` signal, queued on commit once per REFUND ledger row | a `RefundNotification` row per refund, inserted to claim the email before it is sent ([§7.2](refunds.md), [§7.3](payment-ledger.md)) |
| Retail receipt registered with myDATA | `send_invoice_email` | from `send_invoice_to_mydata`, once the MARK is persisted ([§7.4](fiscal-mydata.md)) | `invoice_email_sent` |
| Retail credit document registered with myDATA | `send_credit_email(credit_id)` | from `send_credit_to_mydata` ([§7.4](fiscal-mydata.md)) | `credit_email_sent_<credit id>` in `Order.metadata` |
| Withdrawal statement sent ([§7.5](withdrawal.md)) | `send_withdrawal_received_email(id)` and the staff `send_withdrawal_alert_email(id)` | `WithdrawalService.submit`, queued on commit | the task id (one `EmailLog` delivery per queued task) |
| Dispute opened (staff) | `send_dispute_notification_email` | `charge.dispute.created` webhook | n/a (rare) |
| Dispute lost (staff) | `send_dispute_notification_email(lost=True)` | `charge.dispute.closed` webhook, once per CHARGEBACK row ([§4.2.1](payments.md)) | the ledger row (a repeat records nothing) |

**Confirmation.** An order is announced once, when it is confirmed
(`OrderLifecycleService.confirm`, `src/order/lifecycle/confirmation.py`). An
order with nothing left to pay online (cash or card on delivery, BOX NOW pay
on the go, bank transfer, an online payment already taken) is confirmed as it
is created (`handle_order_created`). A card order (Viva, Stripe) is confirmed
when its payment settles, by every path that settles one: the Stripe
`payment_intent.succeeded` (and a poll), the Stripe
`checkout.session.completed`, the Viva 1796, the Viva return page, the sweep's
read-back. `confirm` claims `Order.confirmed_at` with one
`UPDATE ... WHERE confirmed_at IS NULL` that also requires the order to be due
(`confirmation.due_for_confirmation`: nothing left to pay online, or the
online payment COMPLETED) and not canceled, so however many of those report the
same payment, one sends `order_confirmed`, and its receiver
(`handle_order_confirmed`) queues the customer's confirmation email, the staff
"New order" email and ONE in-app note: payment confirmed for an order paid
online, order placed otherwise. The claim and the signal commit together
(`confirm` runs them in one atomic block): when the announcement fails, the
claim is rolled back, and the order heals itself, because every sight of a
settled payment calls `confirm`, even one that applies nothing: a repeated or
stale Stripe event (`announce_stripe_payment_applied`, the receivers'
already-processed branches), a checkout session seen again
(`settle_paid_checkout_session`), a Viva 1796 already applied
(`viva_settlement.apply_event`), and a poll that finds the payment completed
(`PaymentPollService.get_payment_status`). A card order nobody paid is never confirmed:
nobody is told about it, its failure sends nothing, and its cancel (customer,
staff or the sweep) is silent to the customer (`_cancel_order_locked`
suppresses the CANCELED email and toast when `confirmed_at` is empty), while
its stock and reservations are released as for any cancel. The history note
"Order created", the stock holds, Meta's InitiateCheckout and the agent
outbox still follow creation. A payment that lands after the cancel still
pages staff (`record_payment_after_cancel`, mailed after the settlement commits), and `confirm` never announces a
canceled order, whichever path reports the payment. Orders confirmed before the
column existed carry `created_at` (migration `order` 0115).
`manage.py backfill_confirmed_at` stamps the unconfirmed orders whose
confirmation email went out (`metadata.confirmation_email_sent_at`): that key
is written only after a committed confirmation, so any other order is still to
be confirmed and the backfill never silences its announcement.

Every customer email is sent through `emails.send.send_email` and carries
the transactional `List-ID` and `List-Unsubscribe: mailto:` headers
(`emails.headers.build_headers`); store-staff mail carries no list headers.

**Each order email is an `EmailType`, declared in the `order.emails`
package** (`src/order/emails/`: `customer.py` the emails about an order,
`ops.py` the staff's payment and refund alerts).
`order.received`, `order.payment_confirmed`,
`order.shipped`, `order.delivered`, `order.completed`, `order.canceled`,
`order.returned`, `order.status_refunded`, `order.refunded`,
`order.receipt_issued`, `order.credit_issued`,
`order.withdrawal_received` and the store-facing `team.new_order`,
`team.withdrawal_received`, `team.dispute_opened`, `team.dispute_lost`.
The order emails about a carrier's shipment,
`shipping.acs_out_for_delivery` and `shipping.boxnow_at_locker`, are
declared in their carrier's app (`src/shipping_acs/emails.py`,
`src/shipping_boxnow/emails.py`) through `order.emails.customer.shipment_email`.
A type holds the template pair, the subject (a msgid with plain named
fields, e.g. `Order #{order_id} Status Update - {status_display}`), the
`build_context(obj, env)` that reads the order for it, a `sample(env)` (an
unsaved object graph the preview renders), the recipient resolver, the
gates and whether the store may switch it off (`delivered`, `completed` and
`shipping.acs_out_for_delivery` can be; the rest are required). The task
calls `send_email(type_key, obj)`; choosing *when* to send (the idempotency
claims above) and the bookkeeping after a send stay in the task. A task
returns `True`/`False` by mapping the `Delivery` explicitly
(`emails.send.was_sent`). A mail the pipeline did not send because the store
switched it off or a gate is closed is a deliberate no-op: the task returns
`True`, keeps its reservation and writes no "email sent" note, except the
store-staff tasks, which return `False` for a store with neither a contact
nor an owner address.

**What a pay way adds to the confirmation.** The shopper gets one
confirmation (`order.received`, or `order.payment_confirmed` for an online
payment already captured), and the pay way writes two texts into it. Its
`instructions` (how to pay) show only where the shopper must act to pay: a
bank transfer or BOX NOW pay-on-the-go, while the order is unpaid. Its
`confirmation_note` (for example "the receipt comes with the parcel") shows
for every settlement and payment state, right after the order card (its
number, date and status; in the payment-confirmed email the card also holds
the shipping address); an empty note renders nothing. Both are built by
`order.emails.customer._pay_way_rich_text` (HTML with its relative links resolved on
the store; text with a line for each line break and block, tags stripped),
and the note is served to the storefront
beside `instructions` in each language of the pay way's `translations`.

**The confirmation is the contract's durable record** (art. 8(7) of
Directive 2011/83/EU; a link is not a durable medium, CJEU C-49/11). Both
`order.received` and `order.payment_confirmed` include
`emails/base/_contract_terms.{html,txt}`: the right of withdrawal in the
words of the Directive's model instructions (Annex I(A)) for the period the
order recorded (`Order.withdrawal_period_days`, never the store's window of
today), the withdrawal function's link (`order.storefront_links.
withdrawal_function_url`, `/withdrawal`), who pays the return from
`RETURN_FEES` (nothing when the store has not said), and the seller from the
legal identity (`tenant.legal_identity.identity_lines`: each filled-in
`INVOICE_SELLER_*` field, nothing for a blank one). A second card reminds
the buyer of the legal guarantee of conformity, at least two years (art.
6(1)(l) and 22a, Directive (EU) 2024/825). The task attaches three PDFs
(`order.confirmation_documents.confirmation_attachments`; the form and the
terms rendered with WeasyPrint with no network access): the model
withdrawal form of Annex I(B) in the email's language
(`order.withdrawals.model_form`, the Directive's own words, addressed to the
seller), and the terms of use the order was last placed under
(`Order.terms_version`, set by `OrderLegalAcceptanceService.record` at every
placement, a resumed checkout's included; filled for the orders placed
before it by `order` `0135`), word for word, its relative
links made absolute on the store (`resolve_relative_urls`; the recorded text
is not touched); an order that recorded none (staff created it) gets no
terms. The third is the Commission's harmonised notice of the legal
guarantee (Implementing Regulation (EU) 2025/1960) in the email's language,
its own file, unchanged (`src/order/legal_guarantee/notice_{el,en}.pdf`;
page 1 in colour, page 2 black and white), from the "PDF" archive on the
[Commission's page](https://commission.europa.eu/publications/high-resolution-vector-files-eu-notice-and-label-product-guarantees_en);
a test holds each file's hash. Each PDF is made
on its own, and one that fails is logged and left out: the confirmation
always goes, and its body names only the documents it carries. The admin
preview renders the body as it goes with all three, but not the
attachments. The receipt of a gift card purchase is the record of its own
contract, made with the same functions ([§7.6](withdrawal.md)).

`order.delivered`, `order.completed` and `order.review_request` carry a
`review_links` list: one "Write a review" link per distinct product still
to review (`order.emails.customer._review_links`),
to the product page with the `#write-review` fragment that opens the
storefront's review form. Each item also carries `image_url`, an absolute
128×128 JPEG rendition URL of the product's main photo on the store's
assets host (`product.email_photos.email_photo_urls`, which the checkout
reminder of §6.8 uses too, through
`core.utils.tenant_urls.email_product_thumbnail_url` on the
host `get_tenant_assets_base_url` resolves once per email, falling
back to `MEDIA_STREAM_BASE_URL` when the store has no dedicated `assets*`
domain), or `None` when the product has no main image (and for the
admin's sample preview, whose stand-in products are unsaved); the three
HTML templates render the list through `emails/base/_review_links.html`,
showing a 64×64 decorative thumbnail (`alt=""`: the product name is
printed beside it) and omitting the image entirely when absent. It is empty when the store's `product_reviews`
feature is off, or when `PRODUCT_REVIEWS_PURCHASE_REQUIRED` is on and the
order has no account (a guest order is never a verified purchase). The
link and the review gate agree: a verified purchase
(`product.managers.review.purchase_items`) is a COMPLETED order, or a
DELIVERED one whose pay way is collected on delivery (the shopper paid the
courier or carrier; the order stays DELIVERED until the payout is
reconciled). An online-paid order is COMPLETED milliseconds after the
carrier reports it delivered, before this mail is sent.

**The review reminder** (`order.review_request`, `src/order/communications/review_request.py`,
`order.tasks.send_review_request_emails`) is the second invitation, sent
once, `REVIEW_REQUEST_DELAY_DAYS` days (store setting, default `0`, off: a
store chooses to send it,
validated by `validate_review_request_delay_days_setting`, at most a year)
after the order's first move to DELIVERED. `Order` has no delivery
column, so the time is the `OrderHistory` STATUS row of that move
(`status_updated_at` moves again when a cash-on-delivery order completes
days later); an order created already delivered has no such row and is
never reminded. The beat entry `send-review-request-emails` (daily, per
store, `tenant.tasks.fanout_send_review_request_emails`) takes the orders
still DELIVERED or COMPLETED whose delivery fell between the delay and
the delay plus `REVIEW_REQUEST_CATCH_UP_DAYS` (so a store that switches it
on does not mail its whole history, and a missed run costs nothing).
Each order is read and mailed under an advisory lock on it, then stamped
(`Order.review_request_sent_at`): once it was mailed, was settled without a
mail (nothing left to review, the customer opted out, the store switched the
type off, reviews are off) or failed in a way no retry can fix. A transient
failure leaves it unstamped, so the next run retries. A refusal of the store's
own credentials does too, and ends the run.
`order.emails.customer.unreviewed_products` is the one definition of what is
left to ask for (the delivered and completed mails use it too): a product
the customer has a review of, in any status, is not asked again. The
type is `Kind.MARKETING`: a request for a review is not part of the
order, so `EmailOptOut` applies and the mail carries the unsubscribe
headers and footer; the store can also switch it off.

`order.status_refunded` is the email the REFUNDED status change sends
through `send_order_status_update_email`; `order.refunded` is the one per
refund (`send_refund_confirmation_email`). They share `order_refunded`. The
status template they and `order_returned` build on lives at
`emails/base/order_status` and is no email of its own: no status reaches
a generic fallback (every status that emails has its own type and
template; PENDING, PROCESSING and SHIPPED return before building one).

The admin email preview (`src/emails/preview.py`) renders the
type through `emails.render.render`, the function the task's `send_email`
calls: for a real order through `order.emails.previews.preview_object`, which finds
the refund, receipt, dispute or shipment the email is about, so what it
shows is what that order is sent, subject included
(`tests/integration/emails/test_preview_matches_send.py` sends each
email and compares). An order that has no record the email is about (no
refund, no receipt, no shipment) is reported instead of rendering something
else. Without an order it renders the type's `sample`. A subject lives on
its type and nowhere else.

A receipt or credit mail carries its PDF as an `emails.transport.Attachment`
passed to `send_email`; the bytes are never logged.

Every other domain's emails follow the same pattern (`src/product/emails.py`,
`src/giftcard/emails.py`, `src/b2b/emails.py`, `src/contact/emails.py`,
`src/user/emails.py`,
`src/cart/emails.py`; see `docs/emails/types.md`). A builder states the language of
every translated row it prints (`set_current_language(env.language)`), so a
product, topic or cart line is named in the recipient's language whatever
language the task loaded it in.

The builders read the order's lines (`order_lines`) **inside**
`translation.override`: parler fixes a model's language when the instance
is created, so lines a task prefetched before the override named every
product in the worker's language. Do not prefetch `items` in the task.

**The "your order has shipped" email is honest about timing.** It only
goes out once the order is *genuinely in transit* — `status == SHIPPED`
**and** a courier and a tracking number are present, the number not
of a canceled voucher (`order.tasks.email.has_tracking_to_send`: a cancel leaves
its number on the order) — never at voucher-mint. The
courier voucher mints during checkout (COD) or payment-success (online),
which sets the tracking number while the order is still PROCESSING; the
parcel only becomes SHIPPED later, when the carrier reports it moving
(ACS poll / BoxNow webhook). `send_shipping_notification_email` is
therefore dispatched from **two** events and self-gates on both
conditions: `order_shipment_dispatched` (tracking lands) and the
`order_status_changed`→SHIPPED transition. Whichever fires first finds
the other condition unmet and returns a no-op `True` *without* reserving
the `shipping_notification_email_sent` flag; the second one sends. The first
attempt takes the flag and its retries hold it. A retry that finds nothing to
send (its voucher was canceled, the parcel arrived) gives it back, as does one
that gives up, so the next number is emailed. This
also covers the admin who attaches tracking after flipping to SHIPPED
(or vice-versa). PROCESSING is never a customer email/toast — the
order-received (offline) / payment-confirmed (online) notification
already says "we're preparing your order". So placing a COD order sends
only the confirmation, never "processing" or a premature "shipped".

### 6.2 Locale handling

- `Order.language_code` captured at create time
  (`CheckoutOrderFields._seed_language_code` stores
  `core.utils.i18n.active_language_code()` — the request language
  `src/core/middleware/locale.py: RequestLanguageMiddleware` activates from
  the storefront's `X-Language`), so an order's emails and invoice come
  in the language the customer shopped in.
- Whoever stated no language gets **the store's**, never the platform's:
  `core.utils.i18n.store_language()` is `Tenant.default_locale` of the
  bound store (`LANGUAGE_CODE` only with no store bound).
  `get_user_language` / `get_order_language` fall back to it, and a guest
  product alert remembers the language it was made in
  (`ProductAlert.language_code`).
- Merchant-facing mail (`send_admin_new_order_email`, the dispute,
  low-stock, stale-ACS and B2B-application alerts, the review alert)
  renders, subject included, under `translation.override(store_language())`:
  the worker's active language says nothing about the store. The three
  order-domain ones (`team.new_order`, `team.dispute_opened`,
  `team.dispute_lost`) get their recipients and that language from
  `emails.recipients.store_operators()`: the store's contact and owner
  addresses, one mail each, and **no `settings.ADMINS` fallback**. A store
  with neither address sends nothing (`SKIPPED_NO_RECIPIENT`) and the task
  returns `False`.
- There is no pending-order reminder email. An unpaid online order is
  cancelled by `auto_cancel_stuck_pending_orders` (every 15 minutes), so a
  "complete your order" mail a day later reached an order that was already
  gone.
- A refused create answers 400 with a stable `error.type`
  (`src/order/enum/create_error.py: OrderCreateErrorType`); `detail` and
  `cart` are display text in the request's language, never a contract.
  A cart that fails `CheckoutValidation.validate_cart_for_checkout` is `insufficient_stock`
  or `cart_invalid` (`CartNotReadyError`), and a hold that lapsed between
  the cart check and its conversion is `reservation_unavailable`.
- Every order-email builder (`src/order/emails/customer.py`) runs under
  `translation.override(language)`, and `emails.render.render` renders the
  subject and both bodies under the same override. The language is the
  recipient's, stated by the resolver (`customer_of` uses
  `get_order_language`, `store_operators` the store's language); a task
  passes none.

### 6.3 Customer-notification suppression on chained transitions

Three call paths chain `update_order_status` calls back-to-back.
Without suppression the customer would see two near-identical
emails / toasts within ms:

1. Carrier `_apply_order_status_transition` → DELIVERED →
   `maybe_advance_to_completed(silent_for_customer=True)` → COMPLETED.
2. `handle_payment_succeeded` → PENDING → PROCESSING (then the
   confirmation, `OrderLifecycleService.confirm`, covers the same ground).
3. `order.lifecycle.tracking.advance_to_shipped` ("Ship" on the order's page,
   `add_tracking_info`) → PENDING → PROCESSING → SHIPPED.

`OrderLifecycleService.suppress_customer_status_notifications(order, status)`
pre-stamps two metadata flags:
- `status_update_email_sent_<status>` — short-circuits the email task's
  `_reserve_status_update_email`.
- `suppress_status_ws_<status>` — read by `handle_order_status_changed` to skip
  `notify_order_status_changed_live.delay`.

Internal state still flows: signal fires, `OrderHistory` rows logged, post-save
handler runs. Only user-visible dispatches are skipped.

> Since `handle_order_status_changed` categorically skips the
> customer email/toast for PENDING and PROCESSING (they're internal
> milestones), the PROCESSING suppression in paths 2 and 3 above is
> belt-and-suspenders. The **COMPLETED** suppression in path 1 is still
> load-bearing — COMPLETED *does* normally notify, so the
> DELIVERED→COMPLETED auto-advance must suppress it to avoid a duplicate
> right after the DELIVERED notification.

### 6.4 Live notifications (WebSocket toasts)

- `notify_order_created_live` / `notify_payment_confirmed_live` — one of
  the two when the order is confirmed (`handle_order_confirmed`): payment
  confirmed for an order paid online, order placed otherwise. A failed
  payment has no toast; `NotificationTypeEnum.PAYMENT_FAILED` exists only
  for rows already stored.
- `notify_order_status_changed_live` — meaningful status transitions only.
  Policy lives in `_ORDER_STATUS_COPY` (`src/order/communications/notifications.py`): SHIPPED,
  DELIVERED, COMPLETED, CANCELED. **PENDING and PROCESSING are intentionally
  absent** — they're covered by the order-created / payment-confirmed toasts,
  so surfacing them again would be redundant.
- `notify_order_refunded_live` — refund signal.

There is no standalone "tracking available" toast: at voucher-mint the
parcel has not moved, and the SHIPPED toast covers the rest.

All WS notifications go through `notification.consumers.NotificationConsumer`
and require auth; **guest orders silently get no live notification** (the email
IS sent for guests since it goes to `order.email`).

**Once per dispatch.** Each of these tasks can run more than once (a retry, a
message delivered again, the sweep's copy of a publish, see
`docs/deferred-dispatch.md`). `create_user_notification` writes the
notification with a `dispatch_key` made of the task id, the user, the type,
the link and `distinct_by`, unique among `Notification` rows, so a second
copy gets the first copy's row back (or nothing, when the user has removed
it since) and writes nothing, even when it words the notification
differently. One task can write several notifications of one type and link
to one user when the caller tells them apart with `distinct_by` (the liker
of a comment, `blog.tasks.notify_comment_liked_task`). The push that a new row
queues (`notification.tasks.send_notification_task`) claims the row first
(`NotificationUser.pushed_at`, a compare-and-set) and gives the claim back
when the push fails, so the storefront gets one toast per row. A worker that
dies between the claim and the push loses that toast; the notification stays
in the list.

### 6.5 Marketing email and the unsubscribe link

Marketing mail is the mail a customer did not ask for in the moment:
the re-engagement email (`send_inactive_user_notifications`, `src/user/tasks.py`)
and the abandoned-cart reminder
(`order.tasks.send_checkout_abandonment_emails`). An account gets either only
after a completed purchase, which `send_email` checks (Mail sent without consent
in [`sending.md`](../emails/sending.md)). Neither belongs to a
subscription topic, so there is no `UserSubscription` row for the
unsubscribe link to end. The customer's refusal is therefore kept on the
**account**: `UserAccount.marketing_opted_out_at` (nullable timestamp; the
moment is the proof of when they asked), beside the `EmailOptOut` row that is
the gate.

- The unsubscribe link (`emails.optout`: the `List-Unsubscribe` URL of both
  emails is the endpoint, `POST /api/v1/emails/unsubscribe/<token>`, RFC 8058
  `List-Unsubscribe=One-Click`, no cookies) writes the `EmailOptOut` row.
  The re-engagement body links to the storefront confirm page
  (`optout.confirm_url`), whose button POSTs the same token; a `GET` on the
  endpoint only redirects there, because a link scanner must not opt anyone
  out. The page's second button, "stop all marketing emails", POSTs
  `/api/v1/emails/unsubscribe/<token>/all`: `EmailOptOut("*")` plus, for an
  account, `marketing_opted_out_at` and the end of its active topic
  subscriptions. `marketing_opted_out_at` is written only by
  `user.services.subscription.opt_out_of_marketing` (that route and the
  customer admin).
- **`EmailOptOut` is the one gate.** Every marketing send is a
  `Kind.MARKETING` email type (`emails.declare.marketing_email`), and
  `send_email` skips a recipient with an `EmailOptOut` row for the type,
  for `*` (every marketing type) or, when the type is sent without consent and
  the recipient did not ask for it, for `*without_consent`. No task filters on
  `marketing_opted_out_at`; the field is account state only.
  `emails/0002_import_marketing_opt_outs` gave every account that had the
  flag but no row its `*` row. The pipeline also gives the type
  the RFC 8058 `List-Unsubscribe` headers (Gmail and Yahoo require
  one-click unsubscribe on marketing mail; the HTTPS URI carries a signed
  token, and the relay DKIM-signs both headers).
- **Refusing at the checkout.** `marketingOptOut: true` on the order
  (`OrderCreateFromCartSerializer.marketing_opt_out`) records
  `*without_consent` for the order's email in the order's transaction
  (`CheckoutService._refuse_marketing`), also when the same checkout made again
  resumes its unpaid order. The review request, the re-engagement email and an
  account's checkout reminder stop; a newsletter, a product alert and a guest's
  ticked reminder go on. Sign-up takes the same refusal, from its form or, through a
  provider, from the header `X-Marketing-Opt-Out`. The rules are in Opt-out
  in [`sending.md`](../emails/sending.md).
- A checkout reminder skipped (opt-out, or the type OFF) has its step spent
  (`CheckoutVisit.last_step_hours`), so the next run does not find it again and a
  lifted opt-out never sends an old reminder (§6.8).
- Product alerts (restock, price drop) are marketing types too
  (`product.restock_alert`, `product.price_drop_alert`): each fires once for
  one product the customer picked, and they honour the same opt-out. An
  alert skipped because the type is OFF stays armed; one skipped for an
  opt-out is settled.
- Nothing lifts the opt-out by itself, and staff never do: only the
  customer can, through their own preferences
  (`PATCH /api/v1/user/email-preferences`, `set_marketing_preferences`: a
  row for several types stays and excepts the type, and the flag clears when no
  type is declined any more; `docs/emails/types.md`). A restock or price-drop alert made by a
  signed-in customer who opted out answers `409 email_opted_out`. A
  guest's is a double opt-in: every guest request answers the same `202`,
  and the alert starts only when the link emailed to the address is
  confirmed, which also lifts that address's opt-out of the alert's type
  (`src/product/alerts.py`, `docs/emails/sending.md`). Staff may record an
  objection a customer made by phone or email (Loyalty & Engagement tab:
  saving the field writes `EmailOptOut("*")`); once set the field is
  read-only.

### 6.6 The store's copy of a contact or feedback submission

`contact.tasks.send_contact_notification_email_task` and
`send_feedback_notification_email_task` send the `team.contact_message`
and `team.feedback` types (`src/contact/emails.py`) to the store's operators
(`emails.recipients.store_operators`: the contact address, then the
owner's), rendered from `emails/contact/{contact,feedback}_notification.
{html,txt}` in the **store's** language, subject included. The submitter's
address is `Reply-To` (the type's `reply_to`), so replying answers the
customer; it is checked with `validate_email` first, and anything that is
not one bare address (a line break, a display name, two addresses) is
dropped and the mail goes out without `Reply-To`. Files are never attached:
the mail only says they exist. A task returns `False` when nothing was sent
(no operator address, the type switched off, the feedback feature closed).

### 6.7 Account emails (allauth)

`user.adapter.UserAccountAdapter.send_mail` replaces allauth's own
`send_mail`: each mail allauth can send (`account/email/*`,
`mfa/email/*`, `socialaccount/email/*`) is an email type
(`user.emails.ALLAUTH_TYPES`) sent by `send_email` from a task, so
allauth's `current_site` is not in the context and must not be
(`SITE_ID` is one store's `Site` row: every store would sign as it).
The templates under `src/core/templates/emails/{account,mfa,social}/` read
the store from `build_email_context` instead: `SITE_NAME`, `SITE_URL`,
the logo and theme. See `docs/emails/sending.md` (allauth mail).
`tests/integration/user/test_allauth_email_store_identity.py` discovers
the kinds from the installed allauth, so a template a later allauth adds
fails there until it is covered.

### 6.8 The checkout reminder

A shopper who leaves the checkout without ordering is reminded at each of the
store's `CHECKOUT_ABANDONMENT_REMINDER_HOURS`: a JSON list of hours after the
visit, up to five rising whole numbers from 1 to 168
(`cart.setting_validators.validate_reminder_hours_setting`). **`[]`, the default,
is off**: a store switches the reminder on by saving a list (`[1, 24]`: one email
after an hour, one after a day). Until then no visit is recorded by itself, and a
guest's tick (below) is kept with its time alone, never the address. `src/cart/reminder_switch.py` says whether the store sends any, and
`src/cart/checkout_reminder.py` holds every other rule;
`order.tasks.send_checkout_abandonment_emails` sends what is due, hourly.

- **What a checkout visit is.** `cart.CheckoutVisit`, one row per cart, stamped
  by `POST /cart/quote` for a signed-in shopper: the storefront asks for a quote
  only at the checkout. It is written every `VISIT_RESOLUTION` (5 minutes) at
  most, and a write that fails or meets a locked row never fails or holds up the
  quote. A guest's row exists only once they ticked the box (below); a later
  quote moves its time. A quote with an `X-Cart-Token` (the assistant's) is not
  a visit. Stock reservations are no signal: the storefront reserves only as
  the order is placed, so a shopper who left before that never had one.
- **Who may get one.** The reminder is marketing. Law 3471/2006 art. 11(3)
  allows it without consent only to a customer who can object
  ([quoted](checkout-reminder-notice.md#the-law-behind-the-reminders)), so an account needs a completed
  purchase at the store (`OrderQuerySet.purchased`: paid or handed over, and
  neither canceled nor given back). A newsletter subscription is no ground: its
  consent is to the store's news and offers, not to a message about a cart.
  A guest needs the checkout's marketing box, below. Everybody else gets none.
  An `EmailOptOut` wins over all of it. A refusal of the mail sent without
  consent (§6.5) stops an account's reminder, a newsletter subscriber's too; a
  guest's tick is consent of its own and stands.
- **The guest's box.** `POST /api/v1/cart/checkout-reminder` (`email`,
  `consent: true`, `consentText`) stores the address and the consent (sentence,
  language, IP, user agent, time) on the caller's own guest cart; `DELETE` takes
  them back. The budget is the newsletter form's, 5 a minute per visitor, in a
  scope of its own. The answer is `204` whatever the address, also when the
  address is not stored: its owner opted out (a tick does not lift it), it had
  its sequence (below), the cart's order waits for its payment, or the store
  sends no reminders. The visit then keeps only that the box was ticked, and
  when. The storefront shows the box only while
  `TenantConfig.preferences.checkoutReminders` is true, which is
  `cart.reminder_switch.reminders_are_sent`, the same rule.
- **The sentence** is composed by the storefront's server in the page's language,
  as for the newsletter form, and stored as sent. The limit is the newsletter's
  too: Django cannot tell that caller from another one, so a record proves what
  the storefront showed only as far as the request came through it.
- **A guest is told of the consent first**, by an email of its own
  (`cart.reminder_consent_notice`), gets no reminder until about 12 hours after it, and
  only those of the store's steps it was written with:
  [`checkout-reminder-notice.md`](checkout-reminder-notice.md), which holds the law
  behind the reminders too.
- **Whether the box was ticked.** The cart answers `checkoutReminderRequested`:
  true from the tick until the guest takes it back, orders, or the reminders'
  time is over, so a page that is loaded again knows. It says what this guest
  did on this cart, never the address nor whether a reminder will go to it.
- **How long the address is kept.** It goes with the visit when the order is
  placed, when the guest takes it back, at sign-in and when the reminders' time
  is over. It goes alone (`CheckoutVisitQuerySet.forget_address`, with the
  consent's sentence, language, IP and user agent), the visit keeping the tick,
  after the last step, after a step that could not go out, when its owner
  ordered or was reminded elsewhere, with the erasure of their account, and in
  the same transaction as an opt-out (`src/cart/signals.py`). A visit without an
  address is never reminded.
- **The proof** (`cart.ReminderConsent`) is written with a guest's first
  reminder: the consent and the address's keyed hash, no address and no cart. It
  is deleted `GUEST_SEQUENCE_REST` (30 days) after the last reminder it was used
  for, as the newsletter deletes a sign-up nobody confirmed. A consent nobody can
  have been written to under leaves none; a lost answer counts as written to.
- **An address nobody confirmed.** A guest's address may be somebody else's. An
  address gets one sequence in `GUEST_SEQUENCE_REST` (30 days) per store, unless
  it ordered since, whatever carts it is typed into; a tick for one that had its
  own does not store it. The email says why it came, and unsubscribes from its
  button (one click by `List-Unsubscribe`).
- **Which step is due.** One with more hours than the last sent in the sequence
  and a time after that one's, so changing the list never sends an earlier step
  late. Of several due together the latest goes out alone. A step is sent up to
  `CHECKOUT_REMINDER_CATCH_UP_HOURS` (24) after it was due.
- **Once.** `claim_due_reminder` spends the step under the cart's row lock and
  commits before the email is sent, so two workers never send it twice. A
  failure gives the step back, unless the address itself was refused, and the next run's
  attempt is the same delivery (`DueReminder.delivery_ref`, made of the visit's
  `sequence`, the step's hours and the address's hash), so Resend drops the second
  copy of one it took. SMTP has no such key. When the store changes its list
  between the two attempts, the step then due has other hours and is another
  delivery: if the first one did leave, the shopper gets both. A worker killed
  between the claim and the send loses that step.
- **What ends it.** Order creation deletes the visit in its own transaction, for
  a cart kept until its online payment too. The run also ends it, deleting an
  account's visit or a guest's address, when the shopper ordered since the visit
  (another device) or an order of the cart waits for its payment.
- **What it offers.** Only lines the shopper can order now (`offered_lines`): a
  withdrawn product or one short of stock is left out, and with none left no
  email goes out.
- **What it shows.** Each line's main photo beside its name, by the helper and
  the template the review emails use (`product.email_photos.email_photo_urls`,
  `emails/base/_product_photo.html`); a product without one shows its name alone,
  with no gap. The number of queries does not grow with the lines. It says
  nothing about stock running out: the store has not checked that. The admin's
  preview and Send test show up to two of the store's own active products, those
  with a main photo first and then the newest, and made-up ones only in a store
  that has none (`cart.emails._sample_products`).
- **Coming back.** An account's new visit within a day of a reminder
  (`SEQUENCE_REST`) goes on from the next step; after that it starts again from
  the first. A guest's goes on the same way within the day, and later ends the
  consent they were told of ([`checkout-reminder-notice.md`](checkout-reminder-notice.md)).
- **The sweep** (`cart.tasks.purge_ended_checkout_visits`, hourly, suspended
  stores included, whether or not the store still sends reminders) deletes the
  visits no step can follow, the addresses of guests who were told of an earlier
  end (`forget_told_guests`) and the proofs whose time is over. The database
  holds no constraint from a visit to its cart (`db_constraint=False`): the
  release from before the table deletes carts knowing nothing of it.
- **The link.** An account holder's is `/cart/recover/{uuid}`, which asks them to
  sign in and shows the cart of whoever did. A guest's is
  `/cart/restore/{uuid}`: the page posts the uuid to `POST /api/v1/cart/claim`
  (`CartService.claim`), which opens a guest's cart only, never an account's, and
  answers products and quantities, never the address. The shopper's own cart, the
  one in `X-Cart-Id` or the account's, is kept when it holds products: the link's
  is merged into it by the rules of the sign-in merge
  ([creation](creation.md)) and is gone, its reminders with it. `merged` is true
  when this request added products to some that cart already held: false when the
  link's cart was empty, and when the stock left no room for more. A guest with no
  products goes on with the link's cart, whose reminders go on. The page stores the uuid the answer names. A link
  whose cart is gone adds nothing: the answer is the shopper's own cart while it
  holds products (the link's may be in it since an earlier visit), else a 404. Its
  way out is the unsubscribe page, as a guest has no
  account preferences.
- **What the privacy policy says.** While the store sends reminders
  (`reminders_are_sent`), the policy's `checkout-reminders` marker is replaced by
  a section on them (`_checkout_reminders` in
  `src/page_config/legal_disclosures.py`,
  `src/core/templates/legal/checkout_reminders.html`): who gets one and on which
  legal basis, what is kept, how to stop them and for how long each part is kept.
  While it sends none, the marker leaves nothing. The durations are read, never
  typed: the days a visit is kept (`reminded_for`: the last step's hours and
  `CHECKOUT_REMINDER_CATCH_UP_HOURS`, so at most 8 days), `GUEST_SEQUENCE_REST`
  and the store's `OLD_GUEST_CART_CLEANUP_DAYS`. A change to who gets a reminder,
  to what `CheckoutVisit` or `ReminderConsent` hold, or to when they are deleted
  changes that template too.
