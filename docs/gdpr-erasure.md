# GDPR erasure and data export

A customer erases their account and exports their data from the storefront's Privacy page. Read this before
you add a model or field that holds a person's data, or change erasure, export or a retention sweep.

- `src/user/services/gdpr.py` does both: `compile_user_data` (export) and `anonymise_and_delete_user`
  (erasure).
- **Orders are kept** (tax law, payment reconciliation, finance reports), so erasure clears the buyer's data
  from them instead of deleting them. `src/order/privacy.py` holds what that means.

## What counts as an order's personal data

| Part | What it is |
|---|---|
| `Order.PERSONAL_FIELDS` | contact, delivery address, the customer's note, the invoice counterparty (`Order.BILLING_FIELDS`) |
| `Order.PERSONAL_METADATA` | buyer paths in `metadata`: the browser identity for the Conversions API (`meta`: IP, user agent, `fbp`, `fbc`), the typed cancel reason, `checkout_fingerprint` (the checkout's HMACs and lines) |
| Each carrier's records | through `src/shipping/interfaces.py`: `erase_recipient_data`, `recipient_data`, `orders_written_since` |
| Withdrawal statements (`OrderWithdrawal`) | name, email, reason |

The export lists all four: fields and metadata, statements (`withdrawals`) and what each carrier reported
about the recipient (`carrier`). Erasure clears the same four. A statement keeps its lines, status and date;
its name and email become placeholders, its reason is emptied and staff's note is redacted.
`tests/unit/user/test_erasure_covers_every_order_personal_field.py` holds `PERSONAL_FIELDS` to the staging
anonymiser's list.

**Gift card withdrawal statements** (`GiftCardWithdrawal`) are the buyer's too. The export lists those of the
purchases the subject bought (`gift_card_withdrawals`). Erasure replaces name and email with placeholders,
empties reason and note, and stamps the statement, which then takes no new note. What is owed on it stays
visible to staff (`src/giftcard/privacy.py`).

## Whose orders

`subject_orders` (`src/user/services/subject_records.py`) is the one queryset export and erasure read: the
account's orders plus guest orders placed with one of its **verified** addresses. Guest orders are attached
to the account when it verifies the address (`order.guest_claim`, [order overview](order/overview.md)), and erasure also reads the
unattached ones, so neither depends on the claim having run. Erasure keeps the order
([creation records](order/creation-records.md), §3.7). What hangs off those orders goes with them; a guest
order's promotion redemption and Conversions API logs carry no user, so they are found by the order.

## What the export holds

The bundle is one JSON file.

| Key | What it holds |
|---|---|
| `profile.photo` | the file name and content in base64. A missing file is listed with `content_base64: null`; any other read failure fails the attempt and the task retries |
| `gift_cards` | cards linked to the account (issued to it, or bought signed in, named by `purchase_id`): value, status, expiry, recipient, sender name, message. Never the code |
| `gift_card_purchases` | the account's purchases and guest purchases with a verified address: amount, status, recipient, message, date. Never the code |
| reviews | each review with the store's answer (`store_answer`) and whether and when the customer asked to be told of one |
| `form_answers` | answers to a store's page forms ([forms](builder/forms.md)): sent signed in, or by a visitor whose email field holds a verified address. Each question as it was asked |
| `push_subscriptions` | browser family, language, dates. The endpoint and keys stay private ([web push](web-push.md)) |
| `checkout_visits`, `checkout_reminder_consents` | see [checkout reminders](#checkout-reminders) |
| `newsletter_campaigns` | see [newsletter campaigns](#newsletter-campaigns) |
| `blog_quiz_rewards` | each `BlogQuizCompletion`: post, store-local day, time, points |
| `loyalty.reading_streak` | see [daily reading](#daily-reading) |
| `loyalty` referrals | only the subject's side ([referrals](loyalty-referrals.md)) |

## What erasure does to an order

`order.privacy.erase_orders`, in this order:

1. **Read the buyer's values first**: email, name, phone (also its ten national digits) and typed cancel
   reason. Copies in free text are found by them.
2. **Carriers** (`erase_recipient_data`, given those values for text staff wrote). See below.
3. **Copies in the order's own records** become `[deleted]`: order history (such as "email sent to …" or a
   refund reason), stock log, refund attempts, ledger rows, staff's note on a withdrawal statement
   (`core.utils.redaction`).
4. **The order**:
   - `PERSONAL_FIELDS` are blanked, or set to placeholders for names, email, street and city.
   - `BILLING_FIELDS` are kept when an invoice is issued or owed (`keeps_billing`): a timologio MARK or
     number is recorded, or it is an INVOICE order not canceled, which staff issue by hand from them. A retail
     receipt keeps its own `buyer_snapshot`, a legal document.
   - `PERSONAL_METADATA` is dropped and the order is stamped `personal_data_erased_at`.

**How copies are matched.** The values are the order's, each statement's name, reason and email, and every
address the order's emails went to (one staff corrected included). The longest is replaced first, so a name
inside a reason goes with the reason. A copy cut at its column's length is matched by its start. The orders
are locked first, so no statement or staff note is written between read and erase.

### ACS

- Clears its shipment metadata at `AcsShipment.PERSONAL_METADATA`: the failed request, the note the voucher
  carried, the cancel reason.
- Deletes the call history (`AcsApiCall`) of the orders and every voucher they had (live, multipart children,
  `previous_vouchers`, `orphan_vouchers`, `adopted_voucher`). A call is found by its order or voucher column,
  or by a voucher number as a whole number in its request or answer. A name or phone is never used, because
  two customers can share one.
- Clears checkpoint notes and a COD payout's `parcel_receiver`, in columns and raw rows. The payout's `pod`
  stays: it is the voucher number ACS reported.
- Redacts the buyer's values from staff's notes (a COD received outside ACS with its history copies, and a
  payout's reconciliation note).

### BOX NOW

- Clears its metadata at `BoxNowShipment.PERSONAL_METADATA`, `cancellations[*].reason` included.
- Clears each parcel event's text and raw body at `BoxNowParcelEvent.PERSONAL_RAW`, which holds the webhook's
  `customer` (name, email, phone) and the event text.

## Gift cards

`giftcard.privacy.erase_gift_cards` never touches a card's value or code. It locks the same purchases first, so
a payment landing meanwhile is waited for.

| Card or purchase | What erasure does |
|---|---|
| a closed payment dispute (`GiftCardDispute.close_reason`) | what staff wrote is emptied; the dispute stays |
| a paid or canceled purchase | loses buyer address and name, recipient and message (a minted card holds its own copy) |
| a pending or failed purchase (can still be paid) | loses buyer address and name, so no receipt is sent and the card email names no sender. Keeps recipient and message, which the card is minted from, unless the recipient is the account |
| a card bought for oneself (recipient is an account address or the buyer address), guest or not | loses recipient, sender and message |
| a card bought for somebody else | keeps all of them: delivery and expiry reminder go to that address, and sender and message are part of the gift |
| a card the store issued to the account | loses its recipient fields |

## Other records

### Reviews

The account's reviews are deleted with it, with the store's answers and each answer's whole history, removed
answers included (`product.signals.forget_answers_of_deleted_review`): an answer can name the customer.
Deleting only the review does the same.

### Contact enquiries

Enquiries sent from a verified address are deleted with their attachment rows, and each file goes right after
the erasure commits (`contact.signals.delete_attachment_file`). A rolled-back erasure keeps both. A crash or
storage failure then leaves a file no row names, and the hourly `contact.tasks.reap_unclaimed_attachments`
removes it a week after it was written.

### Form answers

Erasure deletes the same rows the export lists. A plain delete of the account in the admin only takes the link
off them. An answer with no email field from a visitor not signed in names nobody the platform can find: the
store deletes it by hand, or its retention period ends it.

### Device notifications

Erasure deletes push subscriptions through the account foreign key.

### Checkout reminders

A guest who ticked the checkout's marketing box left an address and consent on `cart.CheckoutVisit`
([§6.8](order/emails-and-notifications.md)). The export lists the visits of the account's cart and of guest
carts with a verified address (`checkout_visits`, with when the guest was told of the consent and which
reminder hours that email counted), and erasure deletes them. Both also cover the proof of a consent that a
reminder went out under (`checkout_reminder_consents`), found by the address's keyed hash.

### Newsletter campaigns

`newsletter.CampaignRecipient` records the mailbox by keyed hash, delivery and unsubscribe. The export lists
the campaigns of the account's subscriptions and verified addresses, with the conditions the person was chosen
by. Erasure deletes the subscriptions, which clears the rows' link to the person. The hash stays, as in the
email log, until `EMAIL_LOG_RETENTION_DAYS` after the campaign ended.

### Personal discount codes

A code assigned to one customer ends with their account: switched off, marked `owner_deleted`, row kept so
orders still name it. A marked code is never shown to shoppers and the admin refuses to switch it on until it
is assigned again. `promotion.models.code.end_with_account` is the `on_delete` of `PromotionCode.assigned_to`,
so every account delete does it.

- Erasure also ends a code bound only to a verified address (`assigned_to_email`), and removes the verified
  addresses from every code.
- A code assigned to the account that also names someone else's address is switched off with that address
  blanked, although that person could have redeemed it.
- A code assigned to another account only loses the erased address and stays on.
- A plain or admin delete leaves an address-only code as it is.

### Blog quizzes

The store records a `BlogQuizCompletion` only when it awards points (once per account and post, within the
daily limit). It receives no answers. The policy's `quiz-rewards` section names performance of the loyalty
contract as the basis. Deleting the account removes records and points. Deleting a post removes its
completions and keeps the points history.

### Daily reading

`loyalty.reading_streak` (null without a record) holds the last local reading date, current and longest count,
grace used, completion and the choice to show a comment badge. The date is null when the badge was chosen
before any reading. No article id is sent or stored.

- Erasure deletes the row and its bonuses with the account. A mailbox handover clears the record and choice,
  as the demo reset does for the shared accounts. The staging anonymiser deletes them.
- `loyalty.tasks.purge_expired_reading_streaks` deletes daily, in every store (suspended ones included, rewards
  on or off), a record whose `updated_on` (last read or badge change, also in the export) is
  `LOYALTY_STREAK_RETENTION_DAYS` (90) old. The badge choice goes with it; earned points stay. A choice made
  before the first read is deleted at once when the badge is switched off.
- The `reading-streak` block of the privacy policy renders while the store rewards reading or keeps any record.
  It names performance of the loyalty contract for points (Article 6(1)(b) GDPR) and consent for public display
  of the badge (Article 6(1)(a)), which the customer withdraws by switching the badge off. Without rewards no
  badge is shown and the choice goes with the record.
- The platform policy carries the marker. A store that edited its policy adds the marker or keeps a copy of the
  block, and the page stays pending for review. **Publish the policy with the marker and the loyalty terms before
  switching the reward on.** A buyer who saw the old policy must see the new text before ordering (see
  [creation records](order/creation-records.md)). With rewards off and no records the marker is empty and the
  checkout hash does not change.

### Referrals

Two people share a `loyalty.Referral` row. Erasing one empties their column (`SET_NULL`) and deletes their
`ReferralCode`. The row, which then says nothing about them, stays so a refund can still take the other's points
back.

## Profile photos

Django deletes rows, never files, so a photo is removed by `src/user/services/photo_removal.py`.

| Question | Answer |
|---|---|
| What goes | a deleted account's photo, and one it replaced or cleared. Only files under `uploads/users/`, and only when no other account shows the file. A file the store uses elsewhere (the demo store's authors) stays |
| How it is recorded | a `PhotoRemoval` is written in the transaction that drops the reference (erasure, admin, API): by `UserAccount.save` when the photo changes, by `src/user/signals.py` on delete. The name is read under the row lock |
| When | `user.tasks.remove_profile_photos` runs daily in every store (suspended included) and in `public`, and right after an account delete. A replaced photo waits for the next run, up to a day, because a removal ends in a Cloudflare purge and an account gets only a few a minute |
| How | the task deletes the file, then ten minutes later (`PURGE_DELAY`) `purge_profile_photo_images` purges its images from Cloudflare |

**Why the wait.** The media service hands out a copy of a profile photo for at most 5 minutes from when it asked
Django for the original (`PROFILE_PHOTO_LIFETIME_MS` in `grooveshop-media-stream`'s
`src/MediaStream/common/constants/profile-photo.constant.ts`). Purged earlier, Cloudflare could fetch the copy
again and keep it. The other 5 minutes cover clock differences and answers on their way.

- To raise the lifetime, raise `_MEDIA_COPY_LIFETIME` here first, then the media service once this runs in
  production.
- Cloudflare keeps a photo at most an hour (`PROFILE_PHOTO_CACHE_SECONDS`), so the purge only speeds it up.
- A record carries `purge_from` (empty while the file is there) and is deleted only once Cloudflare purged. A
  photo recorded again meanwhile starts over.
- Both tasks retry a failing Cloudflare over minutes (5 purges a minute for all stores, after a burst of 25). The
  next daily run takes what is left, a file that could not be deleted included, and such a file does not hold
  back the others.
- With files to delete, the task fails when the store's media folder is missing: a volume not mounted.

**A save writes the photo only when that instance changed it**, so a request that loaded the account before
another uploaded a photo leaves the new one alone. An instance that saved a photo in an open transaction writes
it again at each save until commit. Saving an account erased meanwhile raises `UserAccount.NotUpdated` and does
not insert it again.

### Cloudflare that cannot be purged

- **Not configured** (a development machine, tests, staging): nothing is waited for or purged, and the record goes
  with the file.
- **Configured but out of reach**: once any `CLOUDFLARE_PLATFORM_*` setting or the store's own zone or token is
  set, the hosts that serve the store's images must be purged (the shared assets host, and the store's own when on
  the platform's zone or the store has a zone). With a missing zone or token the record stays, and one error is
  logged (`user.services.photo_removal`) with record ids and hosts. Set the missing value: the next daily run
  finishes.
- A store's own assets host outside the platform zone, with no zone or token, is not behind our Cloudflare, so it
  keeps no record.

No log holds a photo's name, since an old one can name a person. Look a record up by id (`user.PhotoRemoval`).

### Photos no record names

Uploads get random names, so a removed name is never given to another photo. A file in `uploads/users/` that no
account shows and no record names can come from a save that rolled back (the file is written before the row
commits), or an erasure before removals were recorded.

- **The weekly sweep** of all uploads ([unreferenced files](unreferenced-files.md)) removes it in stores that
  switched it on, after 60 days. It does not purge caches or reach `public`, and keeps a name it cannot search for.
  It never takes a recorded photo.
- **`manage.py remove_orphaned_profile_photos`** removes the file at once and its images ten minutes later. It
  only lists unless `--delete` is given, leaves files written in the last hour, and fails for a store without a
  media folder.

```bash
uv run python manage.py remove_orphaned_profile_photos --all-tenants
uv run python manage.py remove_orphaned_profile_photos --all-tenants --delete
```

`--all-tenants` reaches the stores; `--tenant public` the platform's accounts.

## Daily sweeps

### Carrier data that arrives late

A parcel still moving keeps being tracked, delivered and paid out, and each write brings the recipient's
details back, often naming who took delivery. `user.tasks.erase_late_carrier_data` runs daily in every store
(suspended included) and runs the carrier erase again for an erased order when a carrier wrote a record of it
within `ERASURE_CARRIER_SWEEP_LOOKBACK_DAYS` (7): a tracking checkpoint, a COD payout (by shipment or voucher), an
ACS call naming the order or any voucher it had (a COD or pickup-list answer is searched for the voucher), a BOX
NOW event or shipment, or an ACS shipment whose personal metadata changed.

The sweep reads only rows written since then (`orders_written_since`). It also clears the billing fields of an
erased order that no longer needs them: an INVOICE order owed an invoice at erasure and canceled since.

### Half-erased orders

The same sweep then finishes orders left half done (`order.privacy.finish_earlier_erasures`): placeholder email
`deleted-<hex>@deleted.invalid` and no `personal_data_erased_at`, found by the trigram index.

- It works in transactional batches of 50: carrier records are cleared, the cancel reason's copies and every
  email address in the history are redacted, `PERSONAL_METADATA` is dropped, the billing rule applied, and the stamp
  written last.
- A failed batch is rolled back, logged and left for the next day; later batches still run.
- A stamped order is never matched again. The sweep can be run by hand from the platform admin's schedule page
  (`erase-late-carrier-data`).

## Stuck data exports

An unfinished `UserDataExport` not updated for `EXPORT_STUCK_AFTER` (twice `CELERY_TASK_TIME_LIMIT`) is dead.
`gdpr.fail_stuck_exports` marks it `FAILED`: when the user lists or requests exports, and inside
`cleanup_expired_data_exports`. A request reuses only `in_flight` rows, so a dead export never blocks a new one.
The storefront offers a new request only once the newest export is not in progress.

**A bundle is on disk only while a row names it.**

- `gdpr.store_export` writes it and marks the row `READY` under the row lock that erasure and
  `fail_stuck_exports` also take. A task whose account was erased or whose export was given up finds no
  `PROCESSING` row and writes nothing.
- A task that starts late finds its row `FAILED` or a newer export (`gdpr.claim_export`) and does nothing. The
  request and the claim each decide under the account lock, so a request during a retry answers with that export.
  Erasure takes the same lock before locking the exports.
- A task whose compilation raises removes what it wrote (`gdpr.fail_export`). `fail_stuck_exports` and erasure
  (`_delete_export_files`) find the path through `gdpr.export_file_path`, so a file written before `file_path` was
  saved is removed too.
- A `READY` bundle stays until it expires; a failed email is sent again without a second file.

## Backups

Erasure and retention sweeps act on the live database and media only. What they delete stays in the encrypted
off-site backups until those age out: 7 days in the database dumps, and restore points kept 7 days and 4 weeks,
so about five weeks in all (`grooveshop-infrastructure/docs/backups.md`).

- `cleanup-old-backups` deletes every day at 02:00 Athens time, before the 01:30 UTC off-site copy, any file under
  `DATABASE_DUMP_DIR` (`backups/`, any folder) older than `DATABASE_DUMP_RETENTION_DAYS`, and fails when it cannot
  list a folder. It leaves out the volume's own `lost+found` (`core.tasks.FILESYSTEM_RECOVERY_FOLDER`).
- A dump written anywhere else is not on the backed-up volume.
- The privacy policy states this (`PRIVACY_BACKUPS_RETENTION` in `src/page_config/legal_texts.py`). Changing either
  retention changes that text, as a new `LEGAL_TEXT_UPDATES` revision.

## Tests

`tests/integration/user/test_gdpr_erasure_completeness.py::test_no_value_of_the_subject_survives_on_what_erasure_keeps`
puts the subject's data where the code puts it (two canceled orders with a typed reason, a restock, a refund,
canceled parcels, carrier records), erases, and searches every text and JSON column of every table for each value.
