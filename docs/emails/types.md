# Emails: the pieces and the registered types

## The pieces

| Module | What it does |
|---|---|
| `types.py` | `EmailType`, the contract of one kind of email, and `Audience`, `Kind`, `Owner`, `RenderEnv`. |
| `declare.py` | `customer_email`, `marketing_email`, `staff_email`, `staff_member_email`, `platform_email`, `operator_alert`: the shapes a domain declares its types with. |
| `registry.py` | `registry`: `register`, `freeze`, `get`, `all_types`, `types_for`. |
| `gates.py` | The four gates a type can list; a condition only one app can judge is a gate of that app's (`cart.emails.RemindersGate`). |
| `recipients.py` | `Recipient(address, language)`, the resolvers `customer_of`, `store_operators`, `platform_operators`, and `store_operator_addresses`, the store's own inbox list (the `Tenant` fields in `STORE_INBOX_FIELDS`). |
| `sender.py` | The `From` (`from_address`) and `Reply-To` (`reply_to`, `store_reply_to`). |
| `headers.py` | `build_headers`: the list headers by kind, and the two builders under it. |
| `optout.py` | The address hash, `is_opted_out`, `opt_out`, the signed unsubscribe token. |
| `views.py`, `urls.py` | `EmailUnsubscribeView`, the RFC 8058 one-click target. |
| `preview.py` | `build_preview`, the admin preview of any registered type, and its form. |
| `figures.py`, `testsend.py` | The per-type sent and failed counts of the admin pages and the dashboard; the admin's Send test. |
| `render.py` | `render`: subject and both bodies in one language; `clean_header_text`; `owner_schema`, the schema a type is read and sent under. |
| `transport.py` | The pipeline's only sender: builds the message and hands it to the transport `EMAIL_TRANSPORT` names (SMTP through Django, or Resend), returning a `Receipt` (provider and its message id). |
| `resend.py` | The Resend HTTP client: which team's key, one `POST` per message, the error text, and the link to the team's suppressions page in Resend's dashboard (`DASHBOARD_SUPPRESSIONS_URL`): nothing removes an address from Resend's list. |
| `send.py` | `send_email`: the whole envelope. |
| `status.py` | `Status`: what became of one recipient's send, shared by `Delivery` and `EmailLog`. |
| `log.py`, `tasks.py` | The `EmailLog` writes of `send_email`, and the retention sweep. |
| `models.py`, `services.py` | `EmailSwitch`, `EmailOptOut`, `EmailLog`, `EmailEvent`, `EmailSuppression`; `set_switch`, the only writer of switches. |
| `admin.py`, `switches.py`, `throttles.py` | The store's and the platform's email pages, the grouping of types on them, and the throttles of the emails endpoints. |
| `customers.py` | Who has bought from the store: the one rule for mail sent without consent (`recipients_of`, `accounts_that_bought`). |
| `preferences.py` | `offered_types`: the marketing types a customer can choose to receive. |
| `events.py`, `webhooks.py`, `suppression.py` | The Resend webhook, the application of a provider event to its log row, and the suppression list (see [`delivery.md`](delivery.md)). |
| `inboxes.py`, `inbox_check.py`, `emails.py` | The store's own inboxes on the suppression list: the store admin's warnings, the owners' and the platform operators' notices, the store profile's send test, and the two store types they send (see Store inboxes on the suppression list in [`delivery.md`](delivery.md)). |
| `checks.py`, `setup.py` | The deploy guard and the check that a store's email setup is complete for the transport in use. |

`emails` is in both `SHARED_APPS` and `TENANT_APPS`: a store's switches and
opt-outs live in its schema, the platform's own in `public`. Its pipeline reads
one thing of a domain app, whether an address has bought (`customers.py`, a lazy
import of `Order`): each app declares its types in `src/<app>/emails.py`, next to the
data its builder reads. `EmailsConfig.ready` imports every app's `emails`
module (`autodiscover_modules`), then freezes the registry.

## An email type

`EmailType` is a frozen, keyword-only dataclass:

- `key`: `order.shipped`, lower-case words joined by dots, at most 64
  characters. It is the switch key, the opt-out key and the default
  `List-ID` (dots become dashes) unless `list_id` is given.
- `title`, `description`, `area`: what the admin will show and group by.
- `audience` (`customer`, `store_staff`, `platform_operator`), `kind`
  (`transactional`, `marketing`), `owner` (`store`, `platform`).
- `basis` (`MarketingBasis`), on every marketing type and on no other: what
  allows the store to send it (Law 3471/2006 art. 11). `consent`: the
  recipient asked for this mail. `existing_customer` (art. 11(3)): a customer
  may be written to about similar products without being asked, as long as they
  could refuse when their address was collected and in every message. Such a type
  goes only to an address or account with a completed purchase, whatever its
  `recipients` answers (see Mail sent without consent in
  [`sending.md`](sending.md)). It also decides what a refusal at the checkout or
  the sign-up covers (see Opt-out in [`sending.md`](sending.md)).
- `required`: legally or functionally required. Never switchable, and it
  cannot be marketing.
- `templates`: `emails/order/order_shipped`, with `.html` and `.txt` beside it.
- `subject`: a `gettext_noop` msgid with plain named fields only
  (`{order_id}`: no attribute or index access, no conversion or format spec;
  checked when the type is built). `render.format_subject` substitutes
  `str(context[name])` and evaluates nothing. A translation that is invalid
  or names another field is logged and the msgid is used, so one bad
  msgstr (.po, Rosetta overlay) cannot stop an email. The result is cleaned
  (see Header safety in [`sending.md`](sending.md)).
- `build_context(obj, env) -> Mapping`: the one reader of the domain, for
  the sent mail and the preview alike. Runs under the recipient's language.
- `sample(env)`: what the preview renders, an object graph that is never
  saved. It may hold saved rows of the store: the checkout reminder's sample
  cart shows the store's own products.
- `recipients(obj) -> Sequence[Recipient]`.
- `gates`: every gate must be open.
- `reply_to(obj) -> Sequence[str]` (optional): where replies go when that is
  not the store's contact address. Only the contact and feedback alerts set
  it: a store's mail to its own staff about a submission is answered to the
  submitter.
- `by_topic`: marketing with basis `consent` whose consent is a topic
  subscription. Its unsubscribe ends that subscription and records no opt-out,
  and the account page offers no switch for it (see
  [`topics.md`](topics.md)).
- `on_refusal`: called, in the event's transaction, with the log row and its
  new status when the provider reports a permanent bounce, an address on its
  own suppression list, a mail it took and could not send (`email.failed`) or a
  complaint about a mail of the type: what it means for the domain's own rows. A
  campaign's subscription ends on a bounce or a complaint
  ([`topics.md`](topics.md)); a gift card counts as not delivered on any of the
  others and on a bounce.
- `on_delivered`: the same, when the provider reports that the recipient's server took
  the mail.
- `on_unsubscribe`: called with the uuid of the mail's log row, in the unsubscribe's
  transaction, when the mail's own link or one-click header is used (a topic mail's
  token names its mail).
- `may_have_left`: whether a request with the mail of a `QUEUED` log row may
  have reached the provider though nobody read its answer. An event is applied
  to such a row too. A campaign's batch answers it from its recipient
  (`newsletter.outcomes`); every other type leaves it out.
- `unsubscribes_from`: the marketing type an unsubscribe from this mail opts out
  of, for a mail to customers that is not marketing itself but tells of the
  consent to that type (`cart.reminder_consent_notice`): it gets that type's
  one-click headers.
- `to_store_inboxes`: the recipients are the store's own inboxes (the
  addresses its `Tenant` row names), not a person the mail is about.
  `staff_email` sets it on every type it declares; only a store type to
  `store_staff` may set it. A skip of such a mail because the inbox is
  suppressed is reported to the store (see Store inboxes on the suppression
  list in [`delivery.md`](delivery.md)).

`switchable` is `not required`; `opt_out_applies` is `kind is MARKETING`.

A type that breaks a rule is not constructed (`ImproperlyConfigured`, every
broken rule named): a bad key, a required marketing type, a marketing type
without a `basis` (or another kind with one), a platform type
for customers, a type to the store's inboxes that is not a store's mail to
its staff. The registry refuses at `register` a duplicate key, and at
`freeze` a missing `.html` or `.txt`, and a template file that sits in a
directory some type uses while no type names it. Only directories the
catalogue already uses are scanned, so the templates of mail that has not
moved onto the pipeline are none of its business.

## Registered types

Declared in `src/order/emails/customer.py`, next to the builders that read the
order:

| Key | About | Requirement / gates |
|---|---|---|
| `order.received`, `order.payment_confirmed` | the `Order` | required; `FeatureGate("cart")` |
| `order.shipped` | the `Order` | required |
| `order.delivered`, `order.completed` | the `Order` | switchable |
| `order.review_request` | the `Order`, `REVIEW_REQUEST_DELAY_DAYS` days after its delivery | **marketing**, `existing_customer`; `FeatureGate("product_reviews")` |
| `order.canceled`, `order.returned` | the `Order` | required |
| `order.status_refunded` | the `Order`, closed as REFUNDED | required |
| `order.refunded` | one refund `PaymentTransaction` | required |
| `order.receipt_issued`, `order.credit_issued` | the `Invoice` / `RetailCredit` (PDF attached) | required; `StoreSwitchGate("MYDATA_ENABLED")` |
| `team.new_order` | the `Order` | switchable, store staff |
| `team.dispute_opened`, `team.dispute_lost` | an `OrderDispute` (order, dispute id, provider) | switchable, store staff |

Declared by the carrier apps through `order.emails.customer.shipment_email`
(`src/shipping_acs/emails.py`, `src/shipping_boxnow/emails.py`): order
emails about the order's shipment, previewed from an order through the
carrier's `shipment_for_order`, with their templates in `emails/order/`:

| Key | About | Requirement / gates |
|---|---|---|
| `shipping.acs_out_for_delivery` | the `AcsShipment` | switchable; `CarrierGate("acs")` |
| `shipping.boxnow_at_locker` | the `BoxNowShipment` | required; `CarrierGate("boxnow")` |

Declared in `src/product/emails.py` (templates in `emails/product_alerts/`; the
ops alert `ops.review_pending` is under Operational alerts below):

| Key | About | Requirement / gates |
|---|---|---|
| `product.restock_alert` | a `ProductAlert` (restock) | **marketing**, `consent`; `FeatureGate("product_alerts")` |
| `product.price_drop_alert` | a `PriceDrop` (the alert and the price reached) | **marketing**, `consent`; `FeatureGate("product_alerts")` |
| `product.review_answered` | a `ProductReview` the store answered, once and only if its customer asked for it on the review ([`review-answers.md`](../review-answers.md)) | **marketing**, `consent`; `FeatureGate("product_reviews")` |
| `product.alert_confirmation` | a guest's pending `ProductAlert` (its confirmation link) | customer, transactional (it answers the request just made); `FeatureGate("product_alerts")` |
| `team.low_stock` | a `LowStock` (the products at their threshold) | switchable, store staff; `FeatureGate("catalogue")` |
| `team.catalogue_file_ready` | a `CatalogueJob`, to the staff member who asked for it (`staff_member_email`; its templates are in `emails/team/`) | switchable, store staff |

Declared in `src/giftcard/emails.py` (`FeatureGate("gift_cards")` on the card's
delivery and reminder; a purchase is confirmed and a withdrawal answered
whether or not the store still sells cards):

| Key | About | Requirement |
|---|---|---|
| `giftcard.delivery` | the `GiftCard`, to its recipient | required |
| `giftcard.purchase_receipt` | the `GiftCardPurchase`, to the buyer | required |
| `giftcard.expiry_reminder` | the `GiftCard`, to its recipient, once the card was delivered | switchable |
| `giftcard.withdrawal_received` | the `GiftCardWithdrawal`, to the buyer: the acknowledgement of their statement | required |
| `team.giftcard_withdrawal_received` | a `GiftCardWithdrawalAlert` (the statement, what is owed, whether the store was told before) | store staff |
| `team.giftcard_not_delivered` | a `GiftCardNotDelivered` (the card, by its number and never its code, and why its address refuses the mail) | switchable, store staff |

**A gift card's address that refuses its mail** (`src/giftcard/delivery.py`).
An attempt is refused when the mail server refuses the recipient for good
(SMTP), when the provider does not accept the request (Resend's 422, whose
answer does not say whether over the address), when it reports a permanent
bounce or an address on its own list after it took the mail (Resend,
`on_refusal`), or when the store's suppression list skips the send. Each counts once on
`GiftCard.delivery_refusals`; a reported bounce also clears `delivered_at`, so
the card shows as not delivered. After three in a row
(`giftcard.managers.MAX_DELIVERY_REFUSALS`) the daily sweep leaves the card
alone and `team.giftcard_not_delivered` goes out, once. For a card staff issued
without a delivery date, which no sweep sends, it goes out at the first. A
corrected recipient address (the next sweep sends the card) or the admin's
"Resend delivery email" (sent at once) starts the count again. A mail the
provider took and then could not send (`email.failed`, its quota for one) is no
refusal: `delivered_at` is cleared and the daily sweep goes on sending the card.
It is counted apart (`GiftCard.delivery_failures`), and staff are told once,
after three in a row, or at the first of a card no sweep sends. Not counted:
gift cards switched off, a mail server that is down or says "try
later", and a refusal that is not about the recipient (the message, our
credentials). The provider's report finds the card by
`GiftCard.delivery_ref`, the uuid of the attempt's `EmailLog` row, so a bounce
of a mail sent by an earlier release changes nothing on its card.

Declared in `src/b2b/emails.py` (`FeatureGate("wholesale")` on all):

| Key | About | Requirement |
|---|---|---|
| `b2b.profile_approved`, `b2b.profile_rejected` | the `BusinessProfile`, to its applicant | required |
| `team.b2b_application` | the `BusinessProfile`, to the store's staff | switchable, store staff |

Declared in `src/contact/emails.py` (the submitter is `Reply-To`):

| Key | About | Requirement / gates |
|---|---|---|
| `team.contact_message` | the `Contact` | switchable, store staff |
| `team.feedback` | the `Feedback` | switchable, store staff; `FeatureGate("feedback")` |

Declared in `src/forms/emails.py` (the visitor is `Reply-To` when the form asked for
an address; at most `FORM_ANSWER_EMAILS_PER_HOUR` an hour,
[`forms.md`](../builder/forms.md)):

| Key | About | Requirement / gates |
|---|---|---|
| `team.form_answer` | a `FormAnswerNotice` (the `FormAnswer`, and whether it is the last mailed for now) | switchable, store staff |
| `team.form_answers_nearly_full`, `team.form_answers_full` | a `FormAnswersPlace` (how many answers the store keeps): at 80% of what it may, and when it may keep no more | switchable, store staff |

Declared in `src/emails/emails.py` (templates in `emails/team/`), about one
of the store's own inboxes on the suppression list (`inboxes.SuppressedInbox`):

| Key | About | Requirement |
|---|---|---|
| `team.inbox_suppressed` | the inbox, to the store's active owners at their own account addresses (one the store suppressed is skipped and logged) | required |
| `team.inbox_check` | the inbox, to that inbox, sent only by the store profile's "Send a test to the alert addresses" as the staff member's test | required |

Declared in `src/user/emails.py` and `src/cart/emails.py`:

| Key | About | Requirement / gates |
|---|---|---|
| `newsletter.campaign` (`src/newsletter/emails.py`) | a `NewsletterCampaign` ([`newsletter.md`](../newsletter.md)) | **marketing**, `consent`, by topic; `FeatureGate("newsletter")` |
| `team.campaign_paused` | the `NewsletterCampaign`, to the store's inboxes, when anything but its own team paused it: the reason and what to do | switchable, store staff |
| `team.campaign_not_started` | the `NewsletterCampaign`, to the store's inboxes, when a scheduled one was not sent at its time: the reason and what to do | switchable, store staff |
| `user.data_export_ready` | the `UserDataExport` | required (GDPR); `FeatureGate("customer_accounts")` |
| `newsletter.confirmation` | the `UserSubscription` (a guest row too) | required (double opt-in); `FeatureGate("newsletter")` |
| `newsletter.already_subscribed` | the `UserSubscription` (a guest row too) | required (the answer to the visitor's own form submission); `FeatureGate("newsletter")` |
| `user.reengagement` | the `UserAccount`, inactive and with a completed purchase | **marketing**, `existing_customer`; `FeatureGate("customer_accounts")`, `ScheduleGate("send-inactive-user-notifications")` |
| `cart.checkout_abandoned` | the `Cart` a shopper left at the checkout, its products with their photos, at each of the store's `CHECKOUT_ABANDONMENT_REMINDER_HOURS`; who may get it, and what the preview shows: [`emails-and-notifications.md`](../order/emails-and-notifications.md) §6.8 | **marketing**, `existing_customer` (a guest's recipient is `consented`: they ticked the box); `FeatureGate("cart")` (a store without accounts reminds its guests) |
| `cart.reminder_consent_notice` | the `ConsentNotice` of a guest who ticked the checkout's reminder box, once and before any reminder: [`checkout-reminder-notice.md`](../order/checkout-reminder-notice.md) | required (it informs of a consent, Directive 2/2011 art. 4(2)(a)); `RemindersGate` (`reminders_are_sent`) |
| `account.*` (12), `mfa.*` (5), `social.*` (2) | an `AllauthMail` | required; `FeatureGate("customer_accounts")`; see allauth mail in [`sending.md`](sending.md) |

### The newsletter form's answer

A form subscribes to the store's default newsletter topic, or to the one it
names (`topic`, set on the page builder's `newsletter_signup`). Only an active
topic of the `NEWSLETTER` category can be named: what the visitor ticks says
"newsletter" and is stored as the proof of their consent, so it must be true of
the topic. Anything else answers `404 newsletter_unavailable`, like a store with
no default topic, an answer about the store and never about the address.
`GET` on the same route takes the same optional `topic` and answers whether the
form can be honoured together with the topic's display name in the request's
language (`name`, or `null` when unavailable) for the storefront's consent
sentence.

`POST /api/v1/user/subscription/newsletter` answers every visitor the same
`202` and does every address-dependent step in `subscribe_to_newsletter_task`,
so neither the body nor the cost tells a known address from a new one. What the
address's owner learns arrives by email: a new, expired-pending, unsubscribed or
bounced address gets `newsletter.confirmation`; an address that is already
ACTIVE gets `newsletter.already_subscribed`, unless an opt-out stops the mail
sent by topic to it: then it is asked to confirm again (see [`topics.md`](topics.md)). An account row's notice carries the
link to `/account/subscriptions/`, except on a store with customer accounts off,
where no account has that page. A guest row's carries no link: the mail
says the address IS subscribed, so it offers no unsubscribe; the copy points
at the unsubscribe link every newsletter carries.

Both mails share the resend cooldown (`NEWSLETTER_RESEND_COOLDOWN`, ten
minutes). The cooldown of the notice lives in
`UserSubscription.already_subscribed_notice_sent_at`, claimed under the row's
lock before the mail is queued, so concurrent submissions send one; the
confirmation keeps using `confirmation_sent_at`, which dates a link an active
row no longer has. A PENDING row inside the cooldown sends nothing: the link
that went out is the answer.
A mail server that permanently refuses every recipient of either mail marks the
row BOUNCED (the same rule, `is_recipient_refused`), so the notice is not queued
again for a dead address; a new submission re-arms it with a fresh link.

The one synchronous exception is about the caller's own data. A signed-in
account that submits one of its own VERIFIED addresses while already confirmed
and not refused
(`holds_active_newsletter_subscription`) gets `status: "already_subscribed"`
in the same `202` and nothing is queued. Every other answer, signed in or not,
carries `status: "pending_confirmation"`. An anonymous request never runs that
check.

### Operational alerts (`ops.*`)

Mails to the store's own staff, for work that needs a person. Each is an
email type declared with `staff_email(..., area="ops")`, so the store's
`EmailSwitch`, the gates and `store_operators()` apply. All are switchable,
store staff, with no list headers. A store with no contact or owner address
gets `SKIPPED_NO_RECIPIENT`; the work still shows on the dashboard counter or
the order note, whatever the switch says.

| Key | About | Declared in | Gate |
|---|---|---|---|
| `ops.shipment_rejected` | a `ShipmentRejected` (order id, carrier, its error, the remedy) | `src/shipping/emails.py` | |
| `ops.webhook_failed` | a `WebhookFailed` (carrier, message id, error) | `src/shipping/emails.py` | |
| `ops.stale_shipments` | a `StaleShipments` (the `AcsShipment` rows, threshold, clock) | `src/shipping_acs/emails.py` | `CarrierGate("acs")` |
| `ops.unremitted_cod` | an `UnremittedCod` (the rows of `_unremitted_cod_rows`) | `src/shipping_acs/emails.py` | `CarrierGate("acs")` |
| `ops.unattributable_cod_payouts` | an `UnattributablePayouts` (counts, payment date) | `src/shipping_acs/emails.py` | `CarrierGate("acs")` |
| `ops.acs_voucher_request_unknown` | a `VoucherRequestUnknown` (order id, how the request ended) | `src/shipping_acs/emails.py` | `CarrierGate("acs")` |
| `ops.acs_unrecognised_vouchers` | an `UnrecognisedVouchers` (the voucher numbers ACS named for the first time, the pickup date) | `src/shipping_acs/emails.py` | `CarrierGate("acs")` |
| `ops.payment_after_cancel` | a `PaymentAfterCancel` | `src/order/emails/ops.py` | |
| `ops.payment_without_order` | a `PaymentWithoutOrder` (the intent id and what Stripe collected) | `src/order/emails/ops.py` | |
| `ops.payment_mismatch` | a `PaymentMismatch` | `src/order/emails/ops.py` | |
| `ops.overcharged` | an `Overcharged` (order, the payment that tipped it, the excess) | `src/order/emails/ops.py` | |
| `ops.refund_failed` | a `RefundFailed` | `src/order/emails/ops.py` | |
| `ops.builder_schedule_failed` | a `ScheduleFailed` (a failed scheduled page publish) | `src/builder/emails.py` | |
| `ops.gift_card_reversal` | a `GiftCardReversal` (the purchase, what went wrong with its payment and the amount that names) | `src/giftcard/emails.py` | none |
| `ops.review_pending` | a `PendingReview` (the review and its product's name as queued) | `src/product/emails.py` | `FeatureGate("product_reviews")` |
| `ops.comment_pending` | a `PendingComment` (the comment and its post's title as queued) | `src/blog/emails.py` | `FeatureGate("blog_comments")` |

`ops.gift_card_reversal` is not behind the gift cards feature, unlike the
other gift card mail: a store that switched the feature off can still have a
sold card whose payment is reversed or disputed, and that alert must not
vanish. The outcomes share one type, one switch and one template (the
headline is chosen in the builder, under the recipient's language).

A task treats a skip by what it protects. The stale digest claims its rows
(`stale_alert_sent`), sends, and releases the claim when nothing was sent
(switched off, nobody to write to, ACS off): the parcels are in the first
digest after the store turns it back on. The order-bound alerts
(`payment_after_cancel`, `payment_mismatch`, `overcharged`, `refund_failed`,
`shipment_rejected`, `acs_voucher_request_unknown`) write their
`OrderHistory` note first, whatever the switch. The two ACS voucher checks
are sent once, when the state begins (`voucher_request_unknown_at`) or the
voucher is first recorded (`AcsUnrecognisedVoucher`), and stay counted on
the dashboard until staff resolve them. Every sender is best-effort: a mail failure never fails the task or
masks the error it reports.

A marketing type is switchable, honours `EmailOptOut` and carries the
RFC 8058 headers. `EmailOptOut` is the ONE gate for every marketing type:
no task filters on `UserAccount.marketing_opted_out_at`. That
field is account state (the admin and the storefront page's "stop all"
button set it; the type-scoped unsubscribe writes `EmailOptOut` alone). In the
customer admin staff may RECORD an objection a customer made
by phone or email (setting the field writes `EmailOptOut("*")`,
`UserAdmin.save_model`); once set the field is read-only, because only the
customer can lift an opt-out, through their own preferences (below).

### The platform's own mail (`platform.*`)

Nine types with `owner=Owner.PLATFORM`, declared with `platform_email` or
`operator_alert`. They are sent from `public` whatever store is bound
(`render.owner_schema`, entered by `send_email` and by `render`, so the
admin preview shows the mail that is sent): the platform's name, logo,
contact address and `"{SITE_NAME}" <DEFAULT_FROM_EMAIL>` sender, never a
store's. They are listed on no store's Settings -> Emails page
(`switches.switch_groups` reads `Owner.STORE` only). All are `required`:
the platform has no switch page, and a billing notice, a password reset, a
changed second factor or an alert to the operators must not be mutable. None carries list headers
(store staff and operators).

| Key | Declared in | About | Audience, language |
|---|---|---|---|
| `platform.billing_expiring`, `platform.billing_expired`, `platform.billing_suspended` | `src/tenant/emails.py` | a `BillingNotice` (the `Tenant` row and the grace days), sent by `tenant.billing._send_stage_email` | the owner (`Tenant.owner_email`), in the store's `default_locale` |
| `platform.billing_stage_copy` | `src/tenant/emails.py` | a `BillingStageCopy` (store, stage), the operators' trail of stages 2 and 3 | `settings.ADMINS` (`platform_operators()`), `settings.LANGUAGE_CODE` |
| `platform.staff_password_reset` | `src/tenant/emails.py` | a `StaffPasswordReset` (the link, built by `tenant.tasks.send_staff_password_reset_email`) | the staff member's address, in the asked store's language |
| `platform.staff_mfa_changed` | `src/tenant/emails.py` | a `StaffMfaChanged` (what changed, `StaffMfaChange`, and when; the password reset page), sent by `tenant.tasks.send_staff_mfa_changed_email` for each change `admin.staff_mfa` makes | the staff member's address, in the language of the store whose admin it was changed in |
| `platform.health_alert` | `src/tenant/emails.py` | a `HealthAlert` (the failed components and their errors), from `monitor_system_health` (`src/tenant/tasks.py`) | `settings.ADMINS`, `settings.LANGUAGE_CODE` |
| `platform.backup_failed` | `src/tenant/emails.py` | a `BackupFailed` (the error), from `scheduled_database_backup` when the dump cannot be queued and from `alert_failed_database_backup`, the dump's errback, when it fails after its last attempt (`src/tenant/tasks.py`) | `settings.ADMINS`, `settings.LANGUAGE_CODE` |
| `platform.store_inbox_suppressed` | `src/tenant/emails.py` | a `StoreInboxSuppressed` (the store, its masked inbox, the settings that name it, the holds; built in the store's schema by `emails.tasks.tell_platform_inbox_suppressed`), once per new hold for every email on a store's alert address | `settings.ADMINS`, `settings.LANGUAGE_CODE` |

The staff reset and the notice of a changed second factor are built under
`public`, which knows only the platform, so the task reads the store's name in the store's schema first and carries it
in the object (`store_name`): the subject and heading name the store, the
rest of the brand is the platform's, sender included. The link still points at
the host that asked, in the store's language.

A failed health alert send is logged and does not mask the failure the task
raises, and the backup task re-raises its own error after a failed alert. The
billing copy never fails the owner's notice it follows. An operator alert goes
to `ADMINS` with a template pair, a translated subject and the platform's
sender (the subject starts `[{site}]`, as the ops alerts do); no code calls
`mail_admins`.

### Email preferences (`GET` and `PATCH /api/v1/user/email-preferences`)

A signed-in customer reads and changes the opt-outs of THEIR OWN account
address (`request.user.email`; nothing in the body names an address).
`emails.preferences.offered_types()` is the list: the store's marketing
types for customers whose gates are open and that the store has not
switched off. `GET` returns `{types: [{key, title, enabled}]}`; `enabled`
is false when an `EmailOptOut` row for the address stops the type
(`optout.stops`: its key, `*` or, for a type sent without consent,
`*without_consent`, unless the row excepts the type). `PATCH {types: [{key, enabled}]}` answers with the same list. A key
that is not an offered marketing type is a `400` (`unknown_email_type`), a
repeated key a `400` (`duplicate_email_type`).

`user.services.subscription.set_marketing_preferences` (a signed-in customer, for
the address the account has once its row is locked) and `set_address_preferences`
(a guest's confirmed alert) are the only writers that lift. In one transaction,
per choice: accepting deletes the type's own row and adds the type to
`except_types` of a row for several types that covers it (`*`,
`*without_consent`), which stays, so the customer's other choices stand
and a type added later is still covered. Declining takes the type off those
lists and records the type's own row (source `account`), except under `*`, which
says it already. When no marketing type is declined any more,
`marketing_opted_out_at` is cleared too, even where such a row remains for the
types added later; while one is declined it stays.
Choosing newsletters by purchases is a choice beside the types: declining it
records its own row under a `*` too, and it never keeps
`marketing_opted_out_at` set.
The admin still only writes (`opt_out_of_marketing`), and the customer's page
lists what their address refused, what they turned back on, where and when
(`UserAdmin.refused_marketing`).

A product alert made by a signed-in customer whose account address opted
out of its type is refused with a `409` (`email_opted_out`) instead of a
`201` that could never be delivered (`product.views.alert`).

A guest's alert is a double opt-in (`src/product/alerts.py`). Every guest
request answers the same `202` and a `detail`, whatever the address holds
(nothing, a live or pending alert, an opt-out), and always enqueues one
task, `request_guest_product_alert_task`, which does every
address-dependent step: it stores the alert INACTIVE and sends
`product.alert_confirmation`, unless the alert is live (and not opted out)
or a link went out in the last 10 minutes. The link opens the storefront's
`/alerts/confirm/<token>`, whose button POSTs to
`POST /api/v1/product/alert/confirm/<token>`; a GET changes nothing, as
link scanners follow GETs. The token is signed under its own salt, names
the store's schema and the alert's uuid, and lasts the newsletter's week
(`CONFIRMATION_TTL`; `410` when expired, `400` for a bad or other-store
token or an alert no longer pending). Confirming activates the alert and is
fresh consent from the address's own inbox: it lifts the address's opt-out
of THAT alert's type only, through `set_address_preferences` (a `*` row
excepts it). The `marketing_opted_out_at` of the account that has the
address, if any, is cleared only when no marketing type is declined any
more. Pending alerts whose link has expired are deleted daily (`purge-unconfirmed-guest-alerts`, every
store including suspended ones).

A task treats a skip by what it protects. An alert, a delivery or a
reminder skipped because its type is OFF (gate closed, or switched off)
stays armed for when it is back on: the product alerts stay active, a gift
card stays undelivered, a low-stock claim is released. One that is settled
for good is not found again: an alert or reminder to a recipient who opted
out, and a step of the checkout reminder (also spent when the store
switched the reminder off, so turning it on later sends no old one).

Customer types are transactional with a `list_id` of their own
(`order_confirmation`, `order_status`, `order_invoice`, ...), so every customer
transactional mail, the two carrier arrival mails (`shipping.acs_out_for_delivery`,
`shipping.boxnow_at_locker`) included, carries a `List-ID` and, when the store has a contact address, a `mailto:`
`List-Unsubscribe`.
The status template that `order_returned` and `order_refunded` build on is
`emails/base/order_status`, not an email.
