# Emails: the pieces and the registered types

This page says what the email pipeline is made of, how an email type is declared, and which types
exist. Read it before adding or changing a type. Sending rules are in [`sending.md`](sending.md).

## The pieces

| Module | What it does |
|---|---|
| `types.py` | `EmailType`, the contract of one kind of email, with `Audience`, `Kind`, `Owner` and `RenderEnv` |
| `declare.py` | `customer_email`, `marketing_email`, `staff_email`, `staff_member_email`, `platform_email`, `operator_alert`: the shapes a domain declares types with |
| `registry.py` | `registry`: `register`, `freeze`, `get`, `all_types`, `types_for` |
| `gates.py` | The four gates a type can list. A condition only one app can judge is that app's own gate (`cart.emails.RemindersGate`) |
| `recipients.py` | `Recipient(address, language)`, the resolvers `customer_of`, `store_operators`, `platform_operators`, and `store_operator_addresses` (the store's inboxes, the `Tenant` fields in `STORE_INBOX_FIELDS`) |
| `sender.py` | `From` (`from_address`) and `Reply-To` (`reply_to`, `store_reply_to`) |
| `headers.py` | `build_headers`: the list headers by kind |
| `optout.py` | The address hash, `is_opted_out`, `opt_out`, the signed unsubscribe token |
| `views.py`, `urls.py` | `EmailUnsubscribeView`, the RFC 8058 one-click target |
| `preview.py` | `build_preview`, the admin preview of any registered type |
| `figures.py`, `testsend.py` | Sent and failed counts for the admin pages and dashboard, and the admin's Send test |
| `render.py` | `render` (subject and both bodies in one language), `clean_header_text`, `owner_schema` |
| `transport.py` | The only sender: builds the message and hands it to the transport `EMAIL_TRANSPORT` names (SMTP or Resend), returning a `Receipt` |
| `resend.py` | The Resend HTTP client, and the link to the team's suppressions page (`DASHBOARD_SUPPRESSIONS_URL`). Nothing removes an address from Resend's list |
| `send.py` | `send_email`, the whole envelope |
| `status.py` | `Status`: what became of one recipient's send, shared by `Delivery` and `EmailLog` |
| `log.py`, `tasks.py` | The `EmailLog` writes and the retention sweep |
| `models.py`, `services.py` | `EmailSwitch`, `EmailOptOut`, `EmailLog`, `EmailEvent`, `EmailSuppression`, and `set_switch`, the only writer of switches |
| `admin.py`, `switches.py`, `throttles.py` | The store's and platform's email pages and the endpoint throttles |
| `customers.py` | Who has bought from the store, the one rule for mail sent without consent |
| `preferences.py` | `offered_types`: the marketing types a customer can choose |
| `events.py`, `webhooks.py`, `suppression.py` | The Resend webhook ([`delivery.md`](delivery.md)) and the suppression list ([`suppression.md`](suppression.md)) |
| `inboxes.py`, `inbox_check.py`, `emails.py` | The store's own inboxes on the suppression list ([`suppression.md`](suppression.md)) |
| `checks.py`, `setup.py` | The deploy guard and the check that a store's email setup is complete |

- `emails` is in both `SHARED_APPS` and `TENANT_APPS`: a store's switches and opt-outs live in its
  schema, the platform's own in `public`.
- Each app declares its types in `src/<app>/emails.py`, next to the data its builder reads.
  `EmailsConfig.ready` imports every app's `emails` module, then freezes the registry.
- The one thing the pipeline reads of a domain app is whether an address has bought (`customers.py`,
  a lazy import of `Order`).

## An email type

`EmailType` is a frozen, keyword-only dataclass.

| Field | Meaning |
|---|---|
| `key` | `order.shipped`: lower-case words joined by dots, at most 64 characters. The switch key, the opt-out key and the default `List-ID` (dots become dashes) unless `list_id` is given |
| `title`, `description`, `area` | What the admin shows and groups by |
| `audience`, `kind`, `owner` | `customer`, `store_staff`, `platform_operator`; `transactional`, `marketing`; `store`, `platform` |
| `basis` | Every marketing type, and no other: why the store may send it (see below) |
| `required` | Legally or functionally required: never switchable, never marketing |
| `templates` | `emails/order/order_shipped`, with `.html` and `.txt` beside it |
| `subject` | A `gettext_noop` msgid with plain named fields only, such as `{order_id}` (see below) |
| `build_context(obj, env)` | The one reader of the domain, for the sent mail and the preview. Runs under the recipient's language |
| `sample(env)` | What the preview renders, never saved. It may hold saved rows of the store (the checkout reminder shows the store's products) |
| `recipients(obj)` | The `Recipient`s |
| `gates` | Every gate must be open |
| `reply_to(obj)` | Optional, when replies should not go to the store's contact address. Only the contact and feedback alerts set it, so a store answers the submitter |
| `by_topic` | Consented marketing whose consent is a topic subscription. Its unsubscribe ends the subscription, records no opt-out, and the account page has no switch for it ([`topics.md`](topics.md)) |
| `on_refusal` | Called in the event's transaction on a permanent bounce, a provider suppression, an `email.failed` or a complaint. A campaign's subscription ends on a bounce or complaint. A gift card counts as not delivered on any but a complaint |
| `on_delivered` | Called when the provider says the recipient's server took the mail |
| `on_unsubscribe` | Called with the log row's uuid when a topic mail's link or one-click header is used |
| `may_have_left` | Whether a `QUEUED` row's request may have reached the provider with its answer unread. An event is then applied to it. A campaign answers from its recipient; others leave it out |
| `unsubscribes_from` | The marketing type an unsubscribe from a non-marketing mail opts out of, such as `cart.reminder_consent_notice` |
| `to_store_inboxes` | The recipients are the store's own inboxes. `staff_email` sets it. A skip because such an inbox is suppressed is reported to the store |

`switchable` is `not required`. `opt_out_applies` is `kind is MARKETING`.

**`basis`** (`MarketingBasis`, Law 3471/2006 art. 11) also decides what a refusal at the checkout or
sign-up covers ("Opt-out" in [`sending.md`](sending.md)):

- `consent`: the recipient asked for this mail.
- `existing_customer` (art. 11(3)): a customer may be written to about similar products without being
  asked, if they could refuse when their address was collected and in every message. It goes only to an
  address or account with a completed purchase, whatever `recipients` answers ("Mail sent without
  consent" in [`sending.md`](sending.md)).

**Subjects.** No attribute or index access, conversion or format spec is allowed, and the type refuses
one when built. `render.format_subject` substitutes `str(context[name])` and evaluates nothing. A
translation that is invalid or names another field is logged and the msgid used, so one bad msgstr
cannot stop an email. The result is cleaned ("Header safety" in [`sending.md`](sending.md)).

**A type that breaks a rule is not built** (`ImproperlyConfigured`, every broken rule named): a bad
key, required marketing, marketing without `basis` (or a basis without marketing), a platform type for
customers, or a type to the store's inboxes that is not a store's mail to its staff. The registry
refuses a duplicate key at `register`, and at `freeze` a missing `.html` or `.txt` and a template file no
type names in a directory some type uses.

## Registered types

### Orders

Declared in `src/order/emails/customer.py`.

| Key | About | Requirement / gates |
|---|---|---|
| `order.received`, `order.payment_confirmed` | the `Order` | required; `FeatureGate("cart")` |
| `order.shipped` | the `Order` | required |
| `order.delivered`, `order.completed` | the `Order` | switchable |
| `order.review_request` | the `Order`, `REVIEW_REQUEST_DELAY_DAYS` days after delivery | **marketing**, `existing_customer`; `FeatureGate("product_reviews")` |
| `order.canceled`, `order.returned` | the `Order` | required |
| `order.status_refunded` | the `Order`, closed as REFUNDED | required |
| `order.refunded` | one refund `PaymentTransaction` | required |
| `order.receipt_issued`, `order.credit_issued` | the `Invoice` / `RetailCredit` (PDF attached) | required; `StoreSwitchGate("MYDATA_ENABLED")` |
| `order.withdrawal_received` | a withdrawal: the acknowledgement the law requires | required |
| `team.withdrawal_received` | a withdrawal, to the store's staff | switchable |
| `team.new_order` | the `Order` | switchable |
| `team.dispute_opened`, `team.dispute_lost` | an `OrderDispute` | switchable |

The carrier apps declare two shipment mails through `order.emails.customer.shipment_email`, previewed
from an order through the carrier's `shipment_for_order`, with templates in `emails/order/`:

| Key | About | Requirement / gates |
|---|---|---|
| `shipping.acs_out_for_delivery` (`src/shipping_acs/emails.py`) | the `AcsShipment` | switchable; `CarrierGate("acs")` |
| `shipping.boxnow_at_locker` (`src/shipping_boxnow/emails.py`) | the `BoxNowShipment` | required; `CarrierGate("boxnow")` |

### Products

Declared in `src/product/emails.py`. The alert `ops.review_pending` is under Operational alerts.

| Key | About | Requirement / gates |
|---|---|---|
| `product.restock_alert` | a restock `ProductAlert` | **marketing**, `consent`; `FeatureGate("product_alerts")` |
| `product.price_drop_alert` | a `PriceDrop` (alert and price reached) | **marketing**, `consent`; `FeatureGate("product_alerts")` |
| `product.review_answered` | a `ProductReview` the store answered, once, if the customer asked on the review ([`review-answers.md`](../review-answers.md)) | **marketing**, `consent`; `FeatureGate("product_reviews")` |
| `product.alert_confirmation` | a guest's pending alert, with its confirmation link | transactional; `FeatureGate("product_alerts")` |
| `team.low_stock` | a `LowStock` | switchable, staff; `FeatureGate("catalogue")` |
| `team.catalogue_file_ready` | a `CatalogueJob`, to the staff member who asked (`staff_member_email`) | switchable, staff |

### Gift cards

Declared in `src/giftcard/emails.py`. The delivery and the reminder have `FeatureGate("gift_cards")`.
A purchase is confirmed and a withdrawal answered even when the store no longer sells cards.

| Key | About | Requirement |
|---|---|---|
| `giftcard.delivery` | the `GiftCard`, to its recipient | required |
| `giftcard.purchase_receipt` | the `GiftCardPurchase`, to the buyer | required |
| `giftcard.expiry_reminder` | the card, to its recipient, once delivered | switchable |
| `giftcard.withdrawal_received` | the `GiftCardWithdrawal`, to the buyer | required |
| `team.giftcard_withdrawal_received` | a `GiftCardWithdrawalAlert` (statement, what is owed, whether the store was told) | switchable, staff |
| `team.giftcard_not_delivered` | a `GiftCardNotDelivered` (the card by number, never its code, and why its address refuses) | switchable, staff |

#### A gift card whose address refuses the mail (`src/giftcard/delivery.py`)

An attempt is **refused** when the mail server refuses the recipient for good (SMTP), Resend does not
accept the request (422), Resend later reports a permanent bounce or an address on its own list, or
the store's suppression list skips the send.

- Each refusal counts once on `GiftCard.delivery_refusals`. A reported bounce also clears
  `delivered_at`, so the card shows as not delivered.
- After 3 in a row (`MAX_DELIVERY_REFUSALS`) the daily sweep leaves the card alone and staff get
  `team.giftcard_not_delivered`, once. A card staff issued without a delivery date, which no sweep
  sends, reports at the first.
- A corrected recipient address (the next sweep sends) or the admin's "Resend delivery email" (sent at
  once) restarts the count.
- A mail Resend took and then could not send (`email.failed`, such as its quota) is no refusal.
  `delivered_at` is cleared, the sweep keeps trying, and it counts on `delivery_failures`. Staff are told
  once, after 3 in a row, or at the first of a card no sweep sends.
- Not counted: gift cards switched off, a mail server that is down or says "try later", and a refusal
  about our message or credentials.
- The provider's report finds the card by `GiftCard.delivery_ref`, the uuid of the attempt's `EmailLog`
  row, so a late bounce of an older attempt changes nothing.

### Business accounts, contact and forms

| Key | Declared in | About | Requirement / gates |
|---|---|---|---|
| `b2b.profile_approved`, `b2b.profile_rejected` | `src/b2b/emails.py` | the `BusinessProfile`, to its applicant | required; `FeatureGate("wholesale")` |
| `team.b2b_application` | `src/b2b/emails.py` | the `BusinessProfile`, to staff | switchable; `FeatureGate("wholesale")` |
| `team.contact_message` | `src/contact/emails.py` | the `Contact` (submitter is `Reply-To`) | switchable |
| `team.feedback` | `src/contact/emails.py` | the `Feedback` (submitter is `Reply-To`) | switchable; `FeatureGate("feedback")` |
| `team.form_answer` | `src/forms/emails.py` | a `FormAnswerNotice`. The visitor is `Reply-To` when the form asked an address ([`forms.md`](../builder/forms.md)) | switchable |
| `team.form_answers_nearly_full`, `team.form_answers_full` | `src/forms/emails.py` | a `FormAnswersPlace`, at 80% of what the store may keep and when full | switchable |

### The store's own inboxes

Declared in `src/emails/emails.py` (templates in `emails/team/`), about one of the store's inboxes on the
suppression list (`inboxes.SuppressedInbox`).

| Key | About | Requirement |
|---|---|---|
| `team.inbox_suppressed` | the inbox, to the store's active owners at their own addresses. One the store suppressed is skipped and logged | required |
| `team.inbox_check` | the inbox, to that inbox, sent only by the store profile's "Send a test to the alert addresses" | required |

### Newsletter, accounts and cart

| Key | Declared in | About | Requirement / gates |
|---|---|---|---|
| `newsletter.campaign` | `src/newsletter/emails.py` | a `NewsletterCampaign` ([`newsletter.md`](../newsletter.md)) | **marketing**, `consent`, by topic; `FeatureGate("newsletter")` |
| `team.campaign_paused` | `src/newsletter/emails.py` | the campaign, to the store's inboxes, when anything but its own team paused it | switchable |
| `team.campaign_not_started` | `src/newsletter/emails.py` | a scheduled campaign not sent at its time | switchable |
| `newsletter.confirmation` | `src/user/emails.py` | the `UserSubscription` (guest rows too) | required (double opt-in); `FeatureGate("newsletter")` |
| `newsletter.already_subscribed` | `src/user/emails.py` | the `UserSubscription` | required (answers the visitor's request); `FeatureGate("newsletter")` |
| `user.data_export_ready` | `src/user/emails.py` | the `UserDataExport` | required (GDPR); `FeatureGate("customer_accounts")` |
| `user.reengagement` | `src/user/emails.py` | an inactive `UserAccount` with a completed purchase | **marketing**, `existing_customer`; `FeatureGate("customer_accounts")`, `ScheduleGate("send-inactive-user-notifications")` |
| `account.*` (13), `mfa.*` (5), `social.*` (2) | `src/user/emails.py` | an `AllauthMail` | required; `FeatureGate("customer_accounts")`; see allauth mail in [`sending.md`](sending.md) |
| `cart.checkout_abandoned` | `src/cart/emails.py` | the `Cart` left at checkout, with product photos, at each of the store's `CHECKOUT_ABANDONMENT_REMINDER_HOURS` ([`emails-and-notifications.md`](../order/emails-and-notifications.md) §6.8) | **marketing**, `existing_customer` (a guest who ticked the box is `consented`); `FeatureGate("cart")`, so a store without accounts reminds its guests |
| `cart.reminder_consent_notice` | `src/cart/emails.py` | the `ConsentNotice` of a guest who ticked the reminder box, once, before any reminder ([`checkout-reminder-notice.md`](../order/checkout-reminder-notice.md)) | required (Directive 2/2011 art. 4(2)(a)); `RemindersGate` |

Customer transactional types have their own `list_id` (`order_confirmation`, `order_status`,
`order_invoice`, ...). So each of them, the carrier arrival mails included, carries a `List-ID` and, when
the store has a contact address, a `mailto:` `List-Unsubscribe`. `emails/base/order_status`, on which
`order_returned` and `order_refunded` build, is a base template and not an email.

## The newsletter form's answer

A form subscribes to the store's default newsletter topic, or the `topic` it names (set on the page
builder's `newsletter_signup`). Only an active topic of the `NEWSLETTER` category may be named, because
what the visitor ticks says "newsletter" and is kept as proof of consent. Anything else, including no
default topic, answers `404 newsletter_unavailable`, which is about the store and never the address.
`GET` on the same route takes the same `topic` and says whether the form can be honoured, with the
topic's display name (`name`, `null` when unavailable) for the consent sentence.

`POST /api/v1/user/subscription/newsletter` answers every visitor `202` and does every address-dependent
step in `subscribe_to_newsletter_task`, so neither body nor timing tells a known address from a new one.
The address's owner learns by email:

| Address | Mail |
|---|---|
| New, UNSUBSCRIBED, BOUNCED, or PENDING with the cooldown over | `newsletter.confirmation` |
| ACTIVE | `newsletter.already_subscribed` |
| ACTIVE but unconfirmed, or opted out of topic mail | `newsletter.confirmation` (asked again, [`topics.md`](topics.md)) |

- An account's notice links to `/account/subscriptions/`, except on a store with accounts off. A guest's
  carries no link: the mail says the address is subscribed, so it offers no unsubscribe, and the copy
  points to the unsubscribe link of every newsletter.
- Each mail has a 10-minute cooldown (`NEWSLETTER_RESEND_COOLDOWN`). The notice's is
  `already_subscribed_notice_sent_at`, claimed under the row lock so concurrent submissions send one;
  the confirmation's is `confirmation_sent_at`. A PENDING row inside it sends nothing.
- A mail server that permanently refuses either mail marks the row BOUNCED
  (`is_recipient_refused`), so nothing is queued again for a dead address. A new submission re-arms it.
- **The one synchronous answer** is about the caller's own data. A signed-in account that submits one of
  its own verified addresses while confirmed and not refused
  (`holds_active_newsletter_subscription`) gets `status: "already_subscribed"` and nothing is queued.
  Every other answer says `pending_confirmation`. An anonymous request never runs that check.

## Operational alerts (`ops.*`)

Mails to the store's staff for work that needs a person, declared with `staff_email(..., area="ops")`,
so the store's `EmailSwitch`, the gates and `store_operators()` apply. All are switchable, store staff,
without list headers. A store with no contact or owner address gets `SKIPPED_NO_RECIPIENT`. The work
still shows on the dashboard counter or order note, whatever the switch.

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

- `ops.gift_card_reversal` is not behind the gift cards feature: a store that turned it off can still
  have a sold card whose payment is reversed or disputed, and that alert must not vanish. Its outcomes
  share one type, switch and template.
- The stale shipment digest claims its rows (`stale_alert_sent`), sends, and releases the claim when
  nothing was sent, so the parcels are in the first digest after the store turns it on again.
- The order-bound alerts (`payment_after_cancel`, `payment_mismatch`, `overcharged`, `refund_failed`,
  `shipment_rejected`, `acs_voucher_request_unknown`) write their `OrderHistory` note first, whatever
  the switch.
- The two ACS voucher checks send once, when the state begins (`voucher_request_unknown_at`) or the
  voucher is first recorded (`AcsUnrecognisedVoucher`), and stay counted on the dashboard until resolved.
- Every sender is best-effort: a mail failure never fails the task or hides the error it reports.

## Marketing and opt-out

A marketing type is switchable, honours `EmailOptOut` and carries the RFC 8058 headers.
**`EmailOptOut` is the one gate for marketing mail.** No task filters on
`UserAccount.marketing_opted_out_at`, which is account state: the admin and the storefront's "stop all"
button set it, and a type-scoped unsubscribe writes `EmailOptOut` alone. Staff may record an objection a
customer made by phone or email (setting the field writes `EmailOptOut("*")`, `UserAdmin.save_model`).
Then the field is read-only, because only the customer can lift an opt-out, through their preferences.

A task treats a skip by what it protects:

- Skipped because the type is off (gate closed or switched off): the alert, delivery or reminder stays
  armed. Product alerts stay active, a gift card stays undelivered, a low-stock claim is released.
- Settled for good and never found again: an alert or reminder to a recipient who opted out, and a
  checkout reminder step, also spent when the store switched the reminder off, so turning it on later
  sends no old one.

## The platform's own mail (`platform.*`)

Nine types with `owner=Owner.PLATFORM`, declared with `platform_email` or `operator_alert`.

- They are sent from `public` whatever store is bound (`render.owner_schema`, used by `send_email` and
  `render`, so the preview shows what is sent), with the platform's name, logo, contact address and
  `"{SITE_NAME}" <DEFAULT_FROM_EMAIL>` sender.
- No store's Settings -> Emails page lists them. The platform admin's Emails page does, and all are
  `required`: a billing notice, password reset, second-factor change or operator alert must not be
  mutable.
- None carries list headers.

| Key | Declared in | About | Audience, language |
|---|---|---|---|
| `platform.billing_expiring`, `platform.billing_expired`, `platform.billing_suspended` | `src/tenant/emails.py` | a `BillingNotice` (the `Tenant` row and the grace days), sent by `tenant.billing._send_stage_email` | the owner (`Tenant.owner_email`), in the store's `default_locale` |
| `platform.billing_stage_copy` | `src/tenant/emails.py` | a `BillingStageCopy` (store, stage), the operators' trail of stages 2 and 3 | `settings.ADMINS` (`platform_operators()`), `settings.LANGUAGE_CODE` |
| `platform.staff_password_reset` | `src/tenant/emails.py` | a `StaffPasswordReset` (the link, built by `tenant.tasks.send_staff_password_reset_email`) | the staff member's address, in the asked store's language |
| `platform.staff_mfa_changed` | `src/tenant/emails.py` | a `StaffMfaChanged` (what changed, `StaffMfaChange`, and when; the password reset page), sent by `tenant.tasks.send_staff_mfa_changed_email` for each change `admin.staff_mfa` makes | the staff member's address, in the language of the store whose admin it was changed in |
| `platform.health_alert` | `src/tenant/emails.py` | a `HealthAlert` (the failed components and their errors), from `monitor_system_health` (`src/tenant/tasks.py`) | `settings.ADMINS`, `settings.LANGUAGE_CODE` |
| `platform.backup_failed` | `src/tenant/emails.py` | a `BackupFailed` (the error), from `scheduled_database_backup` when the dump cannot be queued and from `alert_failed_database_backup`, the dump's errback, when it fails after its last attempt (`src/tenant/tasks.py`) | `settings.ADMINS`, `settings.LANGUAGE_CODE` |
| `platform.store_inbox_suppressed` | `src/tenant/emails.py` | a `StoreInboxSuppressed` (the store, its masked inbox, the settings that name it, the holds; built in the store's schema by `emails.tasks.tell_platform_inbox_suppressed`), once per new hold for every email on a store's alert address | `settings.ADMINS`, `settings.LANGUAGE_CODE` |

- The staff reset and second-factor notice are built under `public`, so the task first reads the store's
  name in the store's schema and passes it (`store_name`). Subject and heading name the store; the rest is
  the platform's brand. The link points at the host that asked, in the store's language.
- A failed health alert does not hide the task's error, and the backup task re-raises its own. The billing
  copy never fails the owner's notice.
- An operator alert goes to `ADMINS` with a template pair, a translated subject starting `[{site}]` and
  the platform's sender. No code calls `mail_admins`.

## Email preferences (`GET` and `PATCH /api/v1/user/email-preferences`)

A signed-in customer reads and changes the opt-outs of their own account address
(`request.user.email`; the body never names an address).

- The list is `emails.preferences.offered_types()`: the store's marketing types for customers whose gates
  are open and that the store did not switch off.
- `GET` returns `{types: [{key, title, enabled}]}`. `enabled` is false when an `EmailOptOut` row stops the
  type (its key, `*`, or `*without_consent` for a type sent without consent, unless the row excepts it).
- `PATCH {types: [{key, enabled}]}` answers the same. An unoffered key is `400 unknown_email_type`, a
  repeated one `400 duplicate_email_type`.

`set_marketing_preferences` (a signed-in customer, for the address the account has once its row is
locked) and `set_address_preferences` (a guest's confirmed alert), both in
`user.services.subscription`, are the only writers that lift an opt-out. In one transaction, per choice:

- **Accepting** deletes the type's own row and adds the type to `except_types` of any multi-type row
  (`*`, `*without_consent`). That row stays, so other choices stand and a later type is still covered.
- **Declining** removes the type from those lists and records its own row (source `account`), except
  under `*`, which says it already.
- When no marketing type is declined any more, `marketing_opted_out_at` is cleared, even if such a row
  remains for types added later.
- "Newsletters chosen by purchases" is a choice beside the types. Declining records its own row, also
  under `*`, and never keeps `marketing_opted_out_at` set.

The admin only writes (`opt_out_of_marketing`), and the customer's page in it lists what the address
refused, turned back on, where and when (`UserAdmin.refused_marketing`).

A product alert by a signed-in customer whose address opted out of its type is refused with
`409 email_opted_out` rather than a `201` that could never be delivered (`product.views.alert`).

## A guest's product alert (`src/product/alerts.py`)

It is a double opt-in.

1. Every guest request answers the same `202` and `detail`, whatever the address holds, and enqueues
   `request_guest_product_alert_task`.
2. The task stores the alert INACTIVE and sends `product.alert_confirmation`, unless the alert is live and
   not opted out, or a link went out in the last 10 minutes.
3. The link opens the storefront's `/alerts/confirm/<token>`. Its button POSTs to
   `POST /api/v1/product/alert/confirm/<token>`. A GET changes nothing, because link scanners follow GETs.
4. The token is signed with its own salt, names the store's schema and the alert's uuid, and lasts a week
   (`CONFIRMATION_TTL`). It is `410` when expired and `400` when bad, from another store, or the alert is no
   longer pending.
5. Confirming activates the alert and is fresh consent: it lifts the address's opt-out of that alert's
   type only (`set_address_preferences`, a `*` row excepts it). The account's
   `marketing_opted_out_at`, if any, is cleared only when no marketing type is declined any more.

Pending alerts with an expired link are deleted daily (`purge-unconfirmed-guest-alerts`, every store,
suspended ones included).
