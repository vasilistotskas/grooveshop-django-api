# GDPR erasure and data export

A customer erases their account and exports their data from the storefront's
Privacy page. `src/user/services/gdpr.py` does both: `compile_user_data` for
the export and `anonymise_and_delete_user` for the erasure. Orders are kept
(tax law, payment reconciliation, finance reports), so erasure clears the
buyer's data from them instead of deleting them. `src/order/privacy.py` holds
what that means. The code wins over this page.

## One definition of an order's personal data

- `Order.PERSONAL_FIELDS`: contact, delivery address, the customer's note, and
  the invoice's counterparty (`Order.BILLING_FIELDS`).
- `Order.PERSONAL_METADATA`: the paths in `metadata` that are the buyer's: the
  browser identity the Conversions API reads (`meta`: IP address, user agent,
  `fbp`, `fbc`), the typed cancel reason (`cancellation.reason`) and the
  checkout's HMACs and lines (`checkout_fingerprint`).
- Each carrier's own records, through the carrier interface
  (`src/shipping/interfaces.py`): `erase_recipient_data`, `recipient_data` and
  `orders_written_since`.
- The order's withdrawal statements (`OrderWithdrawal`: name, email, reason).

The export lists all four: an order's fields and metadata parts, its
withdrawal statements (`withdrawals`), plus what each carrier reported about
its recipient (`carrier`). Erasure clears the same four: a statement keeps its
lines, status and date, its name and email become the placeholders, its reason
is emptied and staff's note is redacted. `tests/unit/user/test_erasure_covers_every_order_personal_field.py`
holds `PERSONAL_FIELDS` to the staging anonymiser's list.

## Gift card withdrawal statements

A statement about a gift card purchase (`GiftCardWithdrawal`: name, email,
reason, staff's note) is the buyer's. The export lists the statements of the
purchases the subject bought (`gift_card_withdrawals`); erasure replaces the
name and email with the placeholders, empties the reason and the note, and
stamps the statement, which then takes no new note. What is owed on it stays
visible to staff. `src/giftcard/privacy.py` does both.

## Whose orders

`subject_orders` in `src/user/services/subject_records.py` is the one queryset the
export and the erasure read. It covers the account's orders and the guest
orders placed with one of its verified addresses, as every other guest record
is. The guest orders of an address are attached to the account when it verifies the
address (`order.guest_claim`, [`docs/order/overview.md`](order/overview.md)); the
export and the erasure still read the unattached ones, so neither depends on the
claim having run. Erasure keeps the order
([`docs/order/creation-records.md`](order/creation-records.md), §3.7). What
hangs off those orders goes with them: a
guest order's promotion redemption and Conversions API logs carry no user,
so they are found by the order.

## Gift cards in the export

`gift_cards` lists the cards linked to the account, the ones "My gift cards"
shows (`giftcard.privacy.export_issued_cards`): those the store issued to it and
those it bought signed in, which name their purchase in `purchase_id`. Each
carries the value it was issued with, the status, the expiry, the recipient, the
sender's name and the message. Its code is not in it.

## Gift card purchases in the export

`gift_card_purchases` lists the gift cards the subject bought: the account's
purchases, and the guest purchases made with one of its verified addresses
(`giftcard.privacy.export_purchases`). Each carries the amount, the status, who
it was for, the message and when. A gift card's code is not in it.

## Gift cards in the erasure

`giftcard.privacy.erase_gift_cards` never touches a card's value or code. It
locks the same purchases first, so a payment landing meanwhile is waited for.

- **What staff wrote when they closed a payment dispute**
  (`GiftCardDispute.close_reason`) is emptied; the dispute itself stays.
- **A paid or canceled purchase** loses the buyer's address and name, the
  recipient and the message. A minted card holds its own copy.
- **A pending or failed purchase** can still be paid. It loses the buyer's
  address and name, so no receipt is sent and the card's email names no sender.
  It keeps the recipient and the message, which its card is minted from, unless
  the recipient is the account itself.
- **A card bought for oneself** (the recipient is one of the account's
  addresses, or the purchase's buyer address), guest or not, loses the
  recipient, the sender and the message.
- **A card bought for somebody else** keeps all of them: the address is the
  recipient's, its delivery and its expiry reminder go there, and the sender's
  name and the message are part of the gift they hold.
- **A card the store issued to the account** loses its recipient fields.

## The profile photo in the export

The bundle is one JSON file, so the photo is inside it: `profile.photo` holds
the file's name and its content as base64 text. A photo whose file is missing
is listed with `content_base64: null`, and the rest of the export goes on. Any
other failure to read it fails the attempt, and the task tries again.

## Reviews and the store's answers

The export lists each review with the store's answer to it (`store_answer`), whether
the customer asked to be told of one and when they were. The account's reviews are
deleted with it, their answers too, and so is the whole history of each answer, one
that staff had removed included (`product.signals.forget_answers_of_deleted_review`):
an answer can name the customer. Deleting only the review does the same.

## Contact attachments

The enquiries sent from one of the account's verified addresses are deleted
with their attachment rows, and each file goes right after the erasure commits
(`contact.signals.delete_attachment_file`, as for every other way an attachment
is deleted). An erasure that rolls back therefore keeps both the rows and the
files. A crash or a storage failure at that moment leaves a file no row names:
the hourly `contact.tasks.reap_unclaimed_attachments` removes every such file a
week after it was written.

## Answers to a page's forms

`form_answers` lists what the subject answered to the forms a store makes in the
page builder ([`docs/builder/forms.md`](builder/forms.md)): the answers sent signed in,
and those of a visitor whose form had an email field that holds one of the
account's verified addresses (`src/forms/privacy.py`). Each question is given as
it was asked. The erasure deletes the same rows; a plain delete of the account in the
admin only takes the link to it off them. An answer without an email field
sent by someone not signed in names nobody the platform can find: the store
deletes it by hand, and its retention period ends it.

## Device notifications

The account export lists [push subscriptions](web-push.md) with the browser
family, language and dates. The endpoint and keys stay private. Account
erasure deletes the subscriptions through the account foreign key.

## Checkout reminders

A guest who ticked the checkout's marketing box left an address and a consent on
their cart's `cart.CheckoutVisit`
([§6.8](order/emails-and-notifications.md)). The export lists the visits of the
account's cart and of guest carts that hold one of its verified addresses
(`checkout_visits`, with when the guest was told of the consent and which reminder
hours that email counted), and the erasure deletes them. Both cover the proof kept of a
consent a reminder went out under too (`checkout_reminder_consents`), found by
the address's keyed hash.

## Newsletter campaigns

`newsletter.CampaignRecipient` says which mailbox a campaign was sent to, by its
keyed hash, whether it was delivered and whether its unsubscribe link was used. The export lists the campaigns of the account's subscriptions and
of its verified addresses (`newsletter_campaigns`), with the conditions the person was chosen by. The erasure deletes the
subscriptions, which clears the rows' link to the person; the hash stays, as in
the email log, until `EMAIL_LOG_RETENTION_DAYS` after the campaign ended.

## What erasure does to an order

`order.privacy.erase_orders`:

1. **The buyer's values are read first.** The order's email, name, phone (also
   its national ten digits) and typed cancel reason are taken while the order
   still holds them. The copies in free text are found by them.
2. **Carriers** (`erase_recipient_data`, given those values for the text
   staff wrote).
   - **ACS:**
     - It clears its shipment metadata at `AcsShipment.PERSONAL_METADATA`:
       the failed request, the customer's note the voucher carried, and the
       cancel reason.
     - It deletes the call history (`AcsApiCall`) of the orders and of every
       voucher they ever had: live, multipart children, `previous_vouchers`
       of a re-mint, `orphan_vouchers`, `adopted_voucher`. A call is found by
       its order or voucher column, or by one of those voucher numbers, as a
       whole number, in its request or answer. A name or a phone is never
       used, because two customers can share one.
     - It clears checkpoint notes and a COD payout's `parcel_receiver`, in
       their columns and in the raw rows. The payout's `pod` stays: it is the
       voucher number ACS reported.
     - It redacts the buyer's values from staff's notes: a COD received
       outside ACS (with its history copies) and a payout's reconciliation
       note.
   - **BOX NOW:**
     - It clears its metadata at `BoxNowShipment.PERSONAL_METADATA`,
       `cancellations[*].reason` included.
     - It clears each parcel event's text and its raw body at
       `BoxNowParcelEvent.PERSONAL_RAW`, which holds the webhook's `customer`
       (name, email, phone) and the event text.
3. **Copies in the order's own records.** The buyer's values become
   `[deleted]` in the order's history (`OrderHistory`: "email sent to …", a
   refund's reason), the stock log, the refund attempts, the ledger rows and
   staff's note on a withdrawal statement (`core.utils.redaction`). The
   values are the order's and each statement's name, reason and email (the
   order's when it was sent, which may since have changed) and every address
   the order's emails went to, one staff corrected since included (the older
   notes name it in their text alone; of a note about an email, only its text
   and its address are searched), longest first
   across all of them, so a name inside a reason goes with the reason. A copy
   cut at its column's length is matched by its start. The orders are locked
   first, so no statement or staff note is written between the read and the
   erase.
4. **The order.**
   - `PERSONAL_FIELDS` are blanked, or set to placeholders for the names,
     email, street and city.
   - `BILLING_FIELDS` are kept when an invoice is issued or owed
     (`order.privacy.keeps_billing`): a timologio MARK or number is
     recorded, or the order is an INVOICE order that was not canceled, which
     staff issue by hand from those fields. The retail receipt keeps its own
     `buyer_snapshot`, a legal document.
   - `PERSONAL_METADATA` is dropped, and the order is stamped
     `personal_data_erased_at`.

## Personal discount codes

A promotion code assigned to one customer ends with their account: it is
switched off, marked `owner_deleted` and keeps its row, so the orders that
used it still name it. A marked code is never shown to shoppers, and the admin
refuses to switch it on until it is assigned again.
`promotion.models.code.end_with_account` is the `on_delete` of
`PromotionCode.assigned_to`, so every delete of an account does it, and the
erasure also ends a code bound only to one of the account's verified addresses
(`assigned_to_email`).

The erasure removes the account's verified addresses from every code. A code
assigned to the account that also names somebody else's address is switched
off with that address blanked, although that person could have redeemed it.
A code assigned to another account only loses the erased address and stays
on. A plain or admin delete of an account leaves a code bound to an address
alone as it is.

## Profile photos

Django deletes rows, never files, so a photo is removed by
`src/user/services/photo_removal.py`:

- **What goes.** The photo of a deleted account, and a photo the account
  replaced or cleared (nothing would name it at erasure time). Only files under
  `uploads/users/`, the folder the photo field uploads to, and only when no
  other account shows the file. A file the store carries elsewhere (the demo
  store's authors) stays.
- **Recorded.** A `PhotoRemoval` is written in the transaction that drops the
  reference, for every way an account or its photo goes (erasure, the admin,
  the API): by `UserAccount.save` when the photo changes, by
  `src/user/signals.py` when the account is deleted. The name recorded is read
  under the row's lock, so it is the photo the change really replaced.
- **When.** `user.tasks.remove_profile_photos` runs daily in every store
  (suspended included) and in `public`, and once more right after an account is
  deleted. It takes up everything recorded in the store, the earlier photos of
  the deleted account included. A replaced photo waits for the next run, up to
  a day: a removal ends in a Cloudflare purge, of which an account has a few a
  minute, and any customer can change their photo as often as they like.
- **How.** In two steps. The task deletes the file at once. Ten minutes later
  (`PURGE_DELAY`) `user.tasks.purge_profile_photo_images` purges the file's images
  from Cloudflare. A run queues it whenever a record still waits, also one an
  earlier run left behind when it failed half way.
- **Why the wait.** The media service hands out a copy of a profile photo for at
  most 5 minutes from when it asked Django for the original
  (`PROFILE_PHOTO_LIFETIME_MS` in grooveshop-media-stream's
  `src/MediaStream/common/constants/profile-photo.constant.ts`). Purged earlier,
  Cloudflare could fetch such a copy again and keep it. The other 5 minutes are
  margin for the clocks of the two services, which have to agree to well within
  it, and for an answer already on its way. No request to the media service is
  needed: its copies expire there. More than those 5 minutes is raised here first
  (`_MEDIA_COPY_LIFETIME`), and there only once this runs in production.
  Cloudflare keeps a photo for an hour at most (`PROFILE_PHOTO_CACHE_SECONDS` in
  the same file), and the purge makes a removal quicker than that.
- **Until it is done.** The record says from when its images may be purged
  (`purge_from`, empty while the file is there), and it is deleted only once
  Cloudflare purged them: a photo with a record is not removed yet. A photo
  recorded again meanwhile (the last account that showed a shared photo went
  during the run) starts over. Both tasks retry a Cloudflare that fails, over
  minutes: it takes 5 purges a minute for all stores together (after a burst of
  25), whose daily runs come due at one time. The next daily run takes up
  whatever is left, a file that could not be deleted included; such a file does
  not hold back the photos whose time has come. A worker of a release that does
  not know the purge task, during a rollout or after a rollback, drops its
  message, and the photo waits for the next run too. With files to delete, the task
  fails when the store's media folder is missing: that is a volume that is not
  mounted, not a store without files.

**Rolling back.** The wait is enough only while the media service keeps a
profile photo for those 5 minutes. A release of it from before that rule (3.15.7
and older) stores photos like any image, and nothing here asks it to drop them.
So roll Django back first, and the media service only once that rollout has
finished. The release of Django before this one flushes the store's images at the
media service for every record it finds, the waiting ones included.

A save writes the photo only when that instance changed it. A request that
loaded the account before another one uploaded a photo leaves the new photo
alone, whatever else it saves. An instance that saved a photo in a transaction
still open writes it again at each save until the commit, so a photo set and
then cleared, or put back, in one transaction ends as it was last set. Saving
an account that was erased meanwhile raises `UserAccount.NotUpdated`; it does
not insert the account again.

### A Cloudflare that cannot be purged

Cloudflare is one of two things:

- **Not configured.** Where no part of it is set (a development machine, tests,
  staging) it counts as not there: nothing is waited for or purged, and the
  record goes with the file.
- **Configured, but out of reach.** Once any `CLOUDFLARE_PLATFORM_*` setting or the
  store's own zone or token is set, the hosts that serve the store's images have
  to be purged: the shared assets host, and the store's own when it is on the
  platform's zone or the store has a zone. The record stays when the zone or the
  token of one is missing. The run logs one error (logger
  `user.services.photo_removal`) with the ids of the records and the hosts that
  were not purged. Set the missing zone or token: the next daily run finishes and
  the records go.

A store's own assets host outside the platform's zone, where the store sets
neither zone nor token, is not behind our Cloudflare. There is nothing to purge
on it, so it keeps no record.

No log holds a photo's name, since an old one can hold a person's: look a record
up by its id (`user.PhotoRemoval`).

### Photos no record names

Uploads get a random name, so the name of a removed file is never given to
another person's photo. Two things leave a file in `uploads/users/` that no
account shows and no record names: an erasure or replacement made before each
was recorded, and an upload whose save was rolled back (the file is written
before the row commits). Two things find them:

- **The weekly sweep** of every upload
  ([`docs/unreferenced-files.md`](unreferenced-files.md)), in the stores that
  switched it on, 60 days after the last reference went. It does not purge the
  caches, does not reach `public`, and keeps a file whose name it cannot look
  for.
- **`manage.py remove_orphaned_profile_photos`**, the file at once and its
  images in Cloudflare ten minutes later, by a task it queues.
  It lists the files and reads only, unless `--delete` is given. A file written
  in the last hour is left out: the request saving it may not have committed.
  It fails for a store without a media folder, also one that never had an
  upload.

```bash
uv run python manage.py remove_orphaned_profile_photos --all-tenants
uv run python manage.py remove_orphaned_profile_photos --all-tenants --delete
```

`--all-tenants` reaches the stores; `--tenant public` the platform's own
accounts. The sweep never takes a recorded photo: the record names the file.

## Carrier data that arrives after the erasure

A parcel still moving goes on being tracked, delivered and paid out, and each
poll, webhook and COD answer writes the recipient's details again. That
includes the last one, which often names who took delivery.

`user.tasks.erase_late_carrier_data` runs daily, fanned out to every store
(suspended included). It runs the carrier erase again for an erased order
when a carrier wrote a record of it within `ERASURE_CARRIER_SWEEP_LOOKBACK_DAYS`
(7). A record is any of these:

- a tracking checkpoint;
- a COD payout, matched by its shipment or by its voucher alone;
- an ACS call naming the order or any voucher it had (a call with neither
  column, a COD or pickup-list answer, is searched for the voucher);
- a BOX NOW event or shipment row;
- an ACS shipment row whose personal metadata a writer changed (those
  writers bump `updated_at`).

Each carrier reads those rows from the ones written since then
(`orders_written_since`), so the sweep's cost follows what the carriers
wrote, not how many orders were ever erased. The lookback is longer than any
gap between two daily runs, so no write is missed. What arrives is cleared
within a day.

The same sweep clears the billing fields of an erased order that does not
need them: an INVOICE order that was owed an invoice at erasure and was
canceled since.

## Blog quizzes

The export's `blog_quiz_rewards` lists each `BlogQuizCompletion` with its
post ID, store-local day, creation time and points. The store records a
completion only when it awards points, to pay once per account and post
and enforce the daily limit. The store receives no answers. The policy's
`quiz-rewards` section names performance of the loyalty contract as the
legal basis. Deleting the account removes the records and points. Deleting
a post removes its completion records and leaves the points history intact.

## Daily reading

The export's `loyalty.reading_streak` holds the last local reading date,
current and longest counts, grace used, completion and the customer's choice
to show a comment badge. It is null without a record. The date is null when
the customer chose the badge before reading. No article identifier is sent
or stored for the streak. Erasure deletes the row and its bonuses with the
account. A mailbox handover clears the reading record and badge choice.
The demo reset does the same for the shared accounts. On staging the
anonymiser deletes reading records, including badge preferences.

Every day `loyalty.tasks.purge_expired_reading_streaks` deletes a record
once its `updated_on`, the date of its last read or last change of the
badge (in the export too), is `LOYALTY_STREAK_RETENTION_DAYS` (default 90)
old. It runs in every store, suspended ones included, with rewards on or
off. The badge choice goes with the record; earned points stay. A choice
made before the first read is deleted at once when the badge is switched
off.

The `reading-streak` generated block renders while the store rewards
reading or keeps any reading record. It explains that awarding points
fulfils the loyalty contract (Article 6(1)(b) GDPR). Public display of the
badge relies on consent (Article 6(1)(a) GDPR). While the store rewards
reading, the customer withdraws it at any time by switching the badge off.
While it does not, no badge is shown, and the choice is deleted with the
record.

Revision 17 of the platform privacy policy puts the marker after the quiz
rewards in Greek and English (migration `0051_privacy_reading_streak`, which
rewrites only untouched platform text). Revision 18
(`0052_privacy_reading_record_note`) corrects the note inside the box, which
shoppers never read, on the same terms. An edited policy keeps its text as
written and the page stays pending for review. As the help for `privacy`
says, the merchant adds the marker or keeps a copy of the block. Publish the
policy with the marker and the loyalty terms before switching the reward on.

With rewards off and no records the marker expands to nothing and the
checkout hash stays the same. While the section appears, a buyer who saw
the old policy must see the updated text before placing the order (see
`docs/order/creation-records.md`).

## Friend referrals

Two people share a `loyalty.Referral` row. Erasing one empties their column
(`SET_NULL`) and deletes their `ReferralCode`; the row, which then says nothing
about them, stays so a refund can still take the other's points back. Each
export holds its subject's side alone
([`docs/loyalty-referrals.md`](loyalty-referrals.md)).

## Half-erased orders

The same daily sweep, as its last step, finishes the orders an erasure left
half done (`order.privacy.finish_earlier_erasures`): those with the
placeholder email `deleted-<hex>@deleted.invalid` and no
`personal_data_erased_at` stamp. It finds them through the email's trigram
index (`order_email_search_ix`).

- It works in batches of 50, each one transaction: their carrier records are
  cleared, the cancel reason's copies and every email address in their
  history are redacted (the buyer's own address is gone), their
  `PERSONAL_METADATA` is dropped and the billing rule applied, and the stamp
  comes last.
- A batch that fails is rolled back, logged and left for the next day. The
  next batch still runs (the batches page by id), and the rest of the sweep
  has already run.

The step is idempotent: a stamped order is never matched again. The sweep
can also be run by hand from the platform admin's schedule page
(`erase-late-carrier-data`).

## Stuck data exports

An unfinished `UserDataExport` (`PENDING` or `PROCESSING`) that has not been
updated for `EXPORT_STUCK_AFTER` (twice `CELERY_TASK_TIME_LIMIT`) counts as
dead: a worker past the hard limit was killed. `gdpr.fail_stuck_exports`
marks it `FAILED`: on demand when the user lists their exports or asks for a
new one (`UserAccountViewSet.data_exports`, `request_data_export`; the
storefront offers a new request only once the newest export is not in
progress), and periodically inside `cleanup_expired_data_exports` for the whole
store. Because
a request (`gdpr.request_export`) only reuses rows that are still `in_flight`,
a dead export (even one whose file could not be removed) never blocks a new one.
Both `fail_stuck_exports` and account erasure (`_delete_export_files`)
resolve the bundle path through `gdpr.export_file_path`, so any JSON file a
killed worker wrote before saving `file_path` is removed from private media
too.

A bundle is only ever on disk while a row names it. `gdpr.store_export` writes
it and marks the row `READY` under the row's lock, which erasure and
`fail_stuck_exports` take too: a task whose account was erased meanwhile, or
whose export was given up on, finds no `PROCESSING` row and writes nothing. A
task that starts late finds its row `FAILED`, or a newer export of the same
user (`gdpr.claim_export`), and does no work. The request and the claim each
decide under the account's lock, so a request made while a retry takes its
export up again answers with that export instead of making a second one. The
erasure takes the same lock, before it locks the exports. A task whose
compilation raises removes what it wrote
(`gdpr.fail_export`). Once `READY` a bundle stays until it expires: an email
that fails is sent again without a second file.

## Backups

Erasure and every retention sweep act on the live database and media only.
What they delete stays in the platform's encrypted off-site backups until
those age out: a row lives on in the database dumps for 7 days, and the
restore points that copy them are kept 7 days and 4 weeks, so up to about
five weeks in all (`grooveshop-infrastructure/docs/backups.md`). The 7 days
hold for every dump: `cleanup-old-backups` deletes, every day at 02:00
Athens time, before the 01:30 UTC off-site copy in winter and in summer, any
file under `DATABASE_DUMP_DIR` (`backups/`, in any folder) older than
`DATABASE_DUMP_RETENTION_DAYS` (`src/settings/schedule.py`), and fails
when it cannot list a folder. The one folder it leaves out is the volume's
own `lost+found` at its root, which the filesystem owns and no dump is
written to (`core.tasks.FILESYSTEM_RECOVERY_FOLDER`). A dump written
anywhere else is not on the backed-up volume. The privacy policy says so
(`PRIVACY_BACKUPS_RETENTION` in `src/page_config/legal_texts.py`); a change
to either retention changes that text, as a new `LEGAL_TEXT_UPDATES`
revision.

## Tests

`tests/integration/user/test_gdpr_erasure_completeness.py::test_no_value_of_the_subject_survives_on_what_erasure_keeps`
puts the subject's data where the code puts it: two orders are canceled
through `OrderCancellation.cancel_order` with a typed reason (a restock, a refund,
both parcels canceled), and the carriers' records are filled. After the erasure,
the test searches every text and JSON column
of every table in the schema for each value.
