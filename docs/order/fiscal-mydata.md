# Order system: retail tax documents (myDATA)

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 7.4 Retail tax documents (myDATA): a receipt at shipment, a credit per refund

`src/order/accounting/mydata/` (builder, client, parser; `service` sends and
cancels, `lookup` asks AADE what it holds, `persistence` writes the row),
`src/order/accounting/invoicing.py` (issuing), `receipt_rules.py` (whether it
may), `receipt_render.py` (the PDF), `src/order/accounting/movement.py`,
`src/order/accounting/credit_documents.py`, the tasks in
`src/order/tasks/` (`receipts.py`, `mydata.py`, `credit_receipts.py`),
`src/order/models/invoice.py` and `retail_credit.py`. The platform issues
**retail** documents only, over the ERP `SendInvoices` channel, with the
tenant's own credentials (`tenant.credentials.mydata_credentials()`):

- **11.1 retail receipt** (ΕΛΠ art. 12(1)): the order's `Invoice` row in force
  (`Order.invoice`, `InvoiceQuerySet.in_force`). One that another took the place of
  is kept too, with `superseded_at`: it was canceled in myDATA
  ([another receipt](fiscal-receipt-canceled.md)), or credited before the sale was put
  back ([kept goods](kept-goods.md)).
- **11.4 retail credit document** (art. 12(4)): a `RetailCredit` row. AADE
  forbids `correlatedInvoices` on 11.4 (error 205, confirmed against the dev
  API on 2026-10-12), so the payload names no receipt and
  `specialInvoiceCategory` 13 ("Δυσχέρεια Συσχέτισης", optional and valid only
  for 11.4/14.30) is not sent; the receipt-to-credit link exists only in
  `RetailCredit.invoice`, the admin and the credit PDF ("Credits receipt X
  (MARK)").

A third document carries no value: the **10.2 return receipt**
(`ReturnReceipt`) of a courier or locker parcel that came back undelivered,
from 1 April 2027. It has its own file,
[`fiscal-return-receipts.md`](fiscal-return-receipts.md); the rest of this one is
about the two above.

Both are classified `E3_561_003` + `category1_1` ("Έσοδα από Πώληση
Εμπορευμάτων"; `category1_3` is services), a pair AADE's combinations sheets
for 11.1 and 11.4 allow.

**Who may issue over this channel.** Retail receipts are issued through a
fiscal device (ΦΗΜ) or a licensed e-invoicing provider (ν.4308/2014 art. 12 §8,
§10); AADE: «δεν μπορεί το ERP να αντικαταστήσει την υποχρέωση χρήσης ΦΗΜ. Μόνο
η επιλογή πιστοποιημένου Παρόχου» (myDATA FAQ 23/5/2022, Q37). The ERP channel
is only for a business AADE exempts from the ΦΗΜ (ΠΟΛ.1002/2014; online sales
are not exempt as such), and since ν.5222/2025 art. 238 (28/7/2025) even exempt
businesses are pointed to timologio or a provider. So the default — and every
store that takes real orders today — is that the store issues its receipts and
credits outside the platform, and the platform issues nothing. A
licensed-provider integration is a parked proposal (issue #197).

**The AADE sandbox is the exception.** Documents sent to
`MYDATA_ENVIRONMENT=dev` (`mydataapidev.aade.gr`, "για τη φάση της ανάπτυξης
και διενέργειας δοκιμών" in the myDATA REST API documentation) are test
registrations, not tax documents. A store that takes no real orders may issue
there without a recorded ground: a demo store (`Tenant.is_demo`), or any store
outside the production deployment (`settings.REAL_ORDERS_DEPLOYMENT` is false
only for `SYSTEM_ENV` `staging`, `dev` and `ci`, so an unknown deployment name
fails closed). `MyDataConfig.issues_to_sandbox_only` is that condition. A real
store in production needs the ground in the sandbox too: the setting defaults
to `dev`, so exempting the sandbox everywhere would let any store that switches
myDATA on email sandbox "receipts" to its customers.

**The demo store's specimen receipt.** A demo store (`Tenant.is_demo`, read
through `bound_tenant()`) cannot show a customer a real receipt: it holds no
ΦΗΜ ground, so a platform receipt exists only when it issues to the AADE
sandbox, and a sandbox "receipt" is a test registration. Instead
`GET /order/{id}/specimen/download` renders, on demand, the same
`invoices/invoice.html` through the same
`receipt_render.build_context` and `receipt_render.render_pdf_bytes` as the real receipt, from an unsaved `Invoice` and the live
order, with a «ΔΕΙΓΜΑ» watermark (a `position: fixed` box, which WeasyPrint
repeats on every page), the title line "SPECIMEN - not a tax document", and no
QR code (nothing is registered, so nothing to verify).
`order.accounting.invoicing.specimen_available` is the one gate, used by the endpoint and
by `OrderDetail.hasSpecimenReceipt`: a demo store AND `receipt_issuable(order)`
(a RECEIPT order at SHIPPED onwards, `RECEIPT_ISSUING_STATUSES`); any other
store and any earlier status answer 404 and `false`. It never issues: no
`Invoice` row, no `InvoiceCounter` slot, no stored file, no myDATA call,
nothing emailed; the PDF is streamed and forgotten. The API exposes the
flag and the download; the storefront button sits beside (never instead of) the
real receipt's `hasInvoice`. Access is the same as the
receipt's: the owner, staff, or a guest holding the order's `?uuid=`
(`/invoice`, `/invoice/download` and the specimen route are all in
`GUEST_UUID_QUERY_ACTIONS`; a uuid never opens an account-owned order, and the
metadata's `downloadUrl` carries the uuid for a guest order). Each call is a
WeasyPrint render on the request worker, so the route carries its own
fail-closed throttle (`OrderSpecimenThrottle`, scope `order_specimen`,
10/minute per user or IP; the shared demo logins pool into one bucket). Pinned
by `tests/integration/order/test_specimen_receipt.py`.

**Settings.** `MYDATA_ENABLED` is the master switch, and
`MYDATA_FHM_EXEMPTION_GROUND` records the legal ground of the store's ΦΗΜ
exemption (the ΠΟΛ.1002/2014 provision, the accountant who confirmed it, the
date). `MyDataConfig.is_ready()` needs both (the ground unless
`issues_to_sandbox_only`), a known `MYDATA_ENVIRONMENT` (anything but `dev` or
`prod` is refused, never guessed), a `MYDATA_REQUEST_TIMEOUT_SECONDS` from 1 to
120 (`REQUEST_TIMEOUT_MAX_SECONDS`: past it the sweep would send an unanswered
document again before the deadline of its last send, every time, and no lookup
could ever decide it), plus the tenant's credentials; until then
nothing is built or sent, whoever asks: `generate_invoice` refuses to issue
(`ReceiptNotIssuable`), the order's "Invoicing & myDATA" actions are hidden and
refused (`OrderAdmin.has_issuing_permission`), the order's Receipt card says the
store issues the receipt outside the platform, and the dashboard shows a danger
alert when the switch is on but the ground is blank (outside the sandbox
exception), or when the environment or the timeout is invalid. Both read
`MyDataConfig.unmet()`, the list of conditions not met, which `is_ready()` is
true exactly when empty, so the dashboard and the issuing gate cannot disagree. "Regenerate receipt" only
re-renders a receipt that exists; it never creates one. The customer sees a
receipt (`hasInvoice`, `/order/{id}/invoice`, `/invoice/download`; a guest with
the order's `?uuid=` too) only once AADE registered it
(`Invoice.is_deliverable`: CONFIRMED and a stored PDF, and for a receipt
with movement indication its parcel left). `MYDATA_AUTO_SUBMIT`
makes the platform issue by itself (`MyDataConfig.issues_automatically()`: the
receipt at shipment, the credits on refunds); with it off the same work is done
by the order's admin actions ("Issue receipt (myDATA)", "Issue credit documents
(myDATA)"), which run whenever myDATA is ready. `MYDATA_INVOICE_SERIES_PREFIX`
and `MYDATA_CREDIT_SERIES_PREFIX` name the two series (`GRVP-2026`,
`GRVC-2026`); the credits have their own gapless counter (`CreditCounter`,
numbers `CRD-YYYY-NNNNNN`). A prefix is refused where it is saved
(`config.validate_series_prefix_setting`) when its series would be longer
than AADE's 50 characters, or it holds a character XML cannot carry, a line
break or a tab: the uid hashes the series as given, and AADE would read
another (the payload leaves such a character out, a parser reads a carriage
return as a line feed).

**The receipt is issued when the order ships.** ΕΛΠ art. 13(a): a retail
receipt for goods is issued "at the delivery or the start of the shipment". The
trigger is `order_shipped` (status SHIPPED, which the carrier polls and
webhooks reach through `update_order_status`, cash-on-delivery orders
included): `handle_order_shipped` dispatches `generate_order_invoice` when
`receipt_issuable(order)` holds (a RECEIPT order at SHIPPED, DELIVERED,
COMPLETED or RETURNED) and `issues_automatically()`. Exactly once:
`generate_invoice` returns the existing row, `submit_document` returns the
existing MARK, and a receipt that already has one is not dispatched again.
That is the path of an order no carrier takes (the merchant's own
`flat_rate` delivery); a courier or locker order's receipt was issued
before the pickup (below), so SHIPPED issues nothing for it.
A refused or unanswered receipt is **never emailed**: the customer's
email (`send_invoice_email`, "Receipt ...") goes out only after AADE registered
it and the PDF carries the MARK; staff resubmit with "Send receipt to myDATA".
A 228 duplicate-uid answer is recovered through `RequestTransmittedDocs`.
The PDF rendered before the registration prints no MARK, so the
save that records the MARK clears it (`persistence._drop_the_unregistered_pdf`)
and `send_invoice_to_mydata` renders the registered one: until then the
receipt is not deliverable (no stored PDF), and a render that fails leaves
a row without a PDF, which that task renders first when it runs again,
without a second submission. A re-render replaces the stored PDF only
once the new one exists (`invoicing._store_pdf`), so a failed one leaves
the old file in place, and only while the row still holds what it was
rendered from (`invoicing._rendered_from`: the MARK, the seller and buyer
snapshots, the movement block): a render that a registration or a newer
regeneration overtook is discarded.

**How the receipt and credit say the order was paid (#1567).** The
payments on the order's ledger and the pay way say it, never the shape of
`Order.payment_id`: checkout gives an unpaid offline order an
`offline_<uuid>` reference too. In
`src/order/accounting/mydata/builder.py`:

- **A receipt, and a credit that closes one** (`_sale_payment_type`), name
  what paid for the goods. An online pay way is a card. Any other pay way
  decides by its settlement, unless the order is paid and its ledger holds
  only a provider's `CHARGE`: that charge paid it. A charge of another
  amount, or one refunded in full, paid for no goods. A sale that was put
  back (`Order.sale_restored_at`, [kept goods](kept-goods.md)) was paid by
  the courier's cash, whatever its pay way is.
- **A credit for money that went back** (`_received_payment_type`) follows
  the payment it went back from: a `CHARGE` is a card, an
  `OFFLINE_COLLECTION` a transfer, and a `COD_COLLECTION` cash, or a card
  where the settlement is the locker's machine.
- **When the pay way was deleted** a collection on the ledger says it, then
  a charge, then `Order.placed_settlement` unless that is `online`.
  Migrations 0124 and 0125 left `online` on every older order whose pay way
  was already gone, so it proves nothing there.
- **When nothing says it** the document is not sent. It is `REJECTED` with
  the code `BUILD`, and its message asks staff to choose the order's payment
  method and to send the document again.

The table gives `paymentMethodDetails.type` for checkout orders. G stands
for the store's `MYDATA_GIFT_CARD_PAYMENT_TYPE`. A plus separates rows.
The charge cases start online with the checkout id still unset and a
charge recorded on the ledger. With a provider id the old builder sent 7
for each of them. There is no separate IRIS settlement in `PaySettlement`.

| Receipt | Before #1567 | Required |
| --- | --- | --- |
| Online, no charge | 6 | 7 (POS / e-POS) |
| Courier cash, before and after staff confirmation | 7 | 3 (cash) |
| Carrier collects before locker pickup, no charge | 7 | 7 |
| Bank transfer, before and after staff confirmation | 7 | 6 (Web Banking) |
| Paid by a charge, online | 6 | 7 |
| Paid by a charge, now courier cash, carrier collection or bank transfer | 3 | 7 |
| The same, a part of the charge refunded | 3 | 7 |
| The same, the whole charge refunded before the order was sent | 3 | 3 for courier cash, 6 for a transfer |
| A charge of another amount, the order still unpaid | 3 | 3 for courier cash, 6 for a transfer |
| Courier cash collected, and a charge beside it | 7 | 3 |
| Carrier collection switched to bank transfer, no charge | 7 | 6 |
| Sale put back for the courier's cash, pay way online or bank transfer | 6 or 7 | 3 |
| Pay way deleted, a collection on the ledger, with or without a charge | 3 or 7 | 3 or 6 by its kind, 7 if placed for the locker's machine |
| Pay way deleted, only a charge on the ledger | 3 | 7 |
| Pay way deleted, nothing on the ledger, not placed online | 7 | 3, 7 or 6, as it was placed |
| Pay way deleted, nothing on the ledger, placed `online` | 3 | Refuse |
| Unknown settlement on an offline order without a charge | 7 | Refuse |

| Gift card | Before #1567 | Required |
| --- | --- | --- |
| Gift card and bank transfer | G + 7 | G + 6 |
| Gift card alone | G | G |
| Gift 40 and courier cash 84, returned, all 40 restored, cash arrives, customer kept goods | G40 + 7×44 | 3×84 |
| Same sale, 20 restored before return, cash arrives, customer kept goods | G40 + 7×64 | G20 + 3×84 |
| Same sale, goodwill of 10 restored before shipping | G40 + 7×74 | G30 + 3×84 |
| Then returned, closing credit | 7×114 | G30 + 3×84 |
| Instead restore 12 more after issue, then return, closing credit | 7×102 | G18 + 3×84 |
| Instead restore the last 30 after issue, then return, closing credit | 7×84 | 3×84 |

| Credit | Before #1567 | Required |
| --- | --- | --- |
| Refund of a bank transfer | 7 | 6 |
| Refund of cash the courier collected, a charge beside it or not | 7 | 3 |
| Refund of a collection at the locker's machine | 7 | 7 |
| Refund of a charge, whatever the pay way is now | 3 | 7 |
| Lost dispute whose goods came back | 7 | 7 |
| Value returned to a gift card on a split bank transfer order | 7 | G |
| Closing credit, gift-card order placed with bank transfer | 3 | G |
| Closing credit, whole split order | 7 | G + 6 |
| Closing credit for the gift-card share left after the whole charge was refunded | 7 | G |
| Closing credit after part of a gift card was credited on a split transfer | 7 | Remaining G + 6 |
| Closing credit, pay way deleted, placed `online`, nothing on the ledger | 3 | Refuse |

The gift row starts with checkout value less what went back strictly
before `Invoice.created_at`, the same cutoff as the receipt total on a
rebuild. The closing credit also deducts gift credits since issue.

**A courier or locker sale's receipt carries the movement and is issued when
its voucher or parcel is recorded, before the pickup (#747).** That part of
this section is its own file:
[`fiscal-movement-receipts.md`](fiscal-movement-receipts.md): when it is
issued, the movement block AADE requires, an unanswered send and the
loss-of-connection indication, and an order canceled before the pickup (its
receipt canceled in myDATA, credited, or held for staff).

**The receipt is for the consideration actually paid: net of money returned
BEFORE it.** A retail receipt (11.1) documents the sale at shipment; a credit
document (11.4) only corrects a receipt that exists (it relates to its MARK).
So money returned before the receipt is issued reduces the receipt and gets NO
credit document: `order.accounting.receipt_rules.refunded_before_receipt` adds up the
allocations (`CreditAllocation`) that moved before the receipt: the REFUND
rows on the payment ledger (less REFUND_REVERSAL, a refund the provider
reported failed), the value returned onto gift cards, and a chargeback staff
decided came with the goods back. Restored loyalty points are NOT in it:
points are a discount that already lowered the lines' gross, so the receipt
never held their value and a refund's points share is never allocated
("Points owe no credit" in [`fiscal-credit-vat-split.md`](fiscal-credit-vat-split.md)).
`_compute_vat_breakdown` takes
that gross off the rates exactly as a credit would
(`credit_documents.credit_breakdown`: the stored allocation's own rates, capped
per rate at what each holds, to the cent, the net derived cumulatively), so the
PDF, `Invoice.total`, `vat_breakdown` and the myDATA payload (`_receipt_lines`
uses the frozen breakdown, one line per rate, when the order's own lines no
longer add up to the receipt) agree. A refund AFTER the receipt row existed
gets its credit: `create_pending_credits` only reads REFUND rows
created at or after `invoice.created_at`, which is the other half of this rule.
If everything was returned before issuance there is no consideration left and
no receipt. Everything is the price, or what paid it when that settled the order
although it fell short (`receipt_rules._is_the_whole_sale`: what the ledger captured,
and the gift card). It may fall short by `PAYMENT_AMOUNT_TOLERANCE`, one cent, the
rule `settle_paid` goes by ([payments](payments.md)): once the 99.99 is back the store
keeps nothing of the 100.00. A payment that fell shorter never settled the order: it is
a part of the price, and the price is what has to go back. A cent the store keeps of a
full payment owes its receipt. Then `generate_invoice` refuses with `ReceiptNotIssuable` ("refunded in
full before its receipt was issued"; the shipment task logs it and issues
nothing; an existing receipt is never affected).

**Value returned onto gift cards is credited like a refund; restored points
are not.** After
the receipt exists, a settled `STORED_VALUE` `RefundAttempt` (value-based
refunds, section 7.2) reverses the sale just as a provider REFUND row does, so
`create_pending_credits` is the ONE path for both: it credits each such attempt
for what its rows actually returned onto gift cards
(`StoredValues.stored_gift_card_returned_by`, not the amount claimed; the
points it restored are a discount and owe no credit), as a `RetailCredit` of
reason REFUND linked by
`refund_attempt` (one document per attempt, exactly one of `refund` /
`refund_attempt`, enforced by the `credit_refund_iff_reason_refund` check), VAT
split by `credit_breakdown`, capped at what the receipt still holds. Its moment
is the first row naming the attempt (`stored_returned_at`), compared with the
receipt row's creation like a provider refund's: before it the receipt was
netted (no credit). `order_stored_value_returned` triggers the reconciliation.
A chargeback still has none. What was refunded before it nets the receipt at
the rates its allocation stored when it was claimed
(`receipt_rules.returned_before_receipt` adds up the `CreditAllocation` rows that
moved before the receipt, a refund by lines at its lines' own rates and a
goodwill amount at the rates it was spread over), and `invoicing._net_of` takes
each rate's gross off, capped per rate at what the rate holds: it never spills
what a rate cannot hold onto another.

**One cut-off: the receipt row's creation.** A NEW receipt nets everything
returned so far. A row that already exists (a retry after a failed render, or
`force=True`) keeps the figures it was issued with, MARK or not
(`_persist_invoice_row`), so money returned since is credited by
`create_pending_credits` and never also subtracted. The full-refund guard
(`receipt_rules.refuse_if_fully_refunded`) applies to every receipt without a MARK, on the
normal and the `force` path, and for an existing row counts only what was
returned before the row was created (`fully_refunded_before_receipt` passes the
row's creation to `refunded_before_receipt` as `before`); a receipt with a
MARK is frozen.

**A chargeback owes a credit document only when the goods came back, and staff
say so.** A lost dispute is the card network taking
money back, not the merchant reversing the sale, so the receipt stands when the
customer kept the goods. When they came back or never arrived the sale is
reversed in fact, and art. 12(4) (a credit "in the case of discounts or
refunds") applies. Nothing on the ledger tells the two apart, so an order with
a CHARGEBACK row offers the "Settle chargeback (goods)" action: «Το προϊόν
επιστράφηκε / δεν παραδόθηκε» or «Ο πελάτης κράτησε το προϊόν».
`order.accounting.chargebacks.decide_chargebacks` writes one `ChargebackDecision` per
CHARGEBACK row (no row = undecided), for every chargeback of the order, with
`decided_by`, `decided_at` and a note in the order history. Returned goes
through the one credit path: `create_pending_credits` credits each such
chargeback once (`RetailCredit.reason` CHARGEBACK, `chargeback` one-to-one with
the ledger row), for what the chargeback took of the sale
(`Overcharge.excess_of_dispute` says what it took beyond it), capped at what the
receipt still holds (a receipt with nothing left is refused with a note, as for a
refund), on the same cut-off as a refund with the decision as
its moment: a decision made before the receipt row existed nets the receipt
(its allocation is one of those `refunded_before_receipt` adds up, so a
full return means no receipt), one made after it is credited. Kept credits
nothing. Idempotent. A returned decision can be changed back only until the
order has a receipt row (after it the receipt was netted or a credit is owed,
and `ChargebackDecisionError` refuses); kept can still become returned. An
undecided dispute is the dashboard counter "Lost disputes to settle"
(`OrderQuerySet.awaiting_chargeback_decision`, list filter
`?chargeback=undecided`), and the lost-dispute email says to decide. The
decision does not touch the ledger, `payment_status` or loyalty. A chargeback
recorded before the decision is not netted into a receipt
(`refunded_before_receipt` counts only decided rows).

**Credit documents.** `order.accounting.credit_documents.create_pending_credits(order_id)`
is the one reconciliation (under the order row lock, idempotent) and the
`issue_pending_credits` task wraps it and also resubmits any credit not
registered yet. It is dispatched by:

- `handle_order_refunded`: every refund path ends in
  `RefundBooking.book_refund` and signals `order_refunded` once per REFUND
  row (in-app refund, the staff "Refund" action, `cancel_order`, Stripe
  `refund.created`, Viva reversal 1797), so each refund gets one document,
  `RetailCredit.refund` being one-to-one;
- `handle_order_post_save` when `payment_status` becomes CANCELED (an order
  closed unpaid, `Order.settle_unpaid_payment`: the refused or uncollected COD
  parcel that came back RETURNED);
- `decide_chargebacks` when staff decide the goods came back
  (`request_credit_documents`, the same `MYDATA_AUTO_SUBMIT` gate);
- the receipt's own success, for the credits that waited for its MARK.

What it creates: one credit per ledger REFUND row recorded after the receipt
row existed, for exactly the refunded amount; one per CHARGEBACK row whose
goods staff decided came back, decided after the receipt row existed (capped at
what the receipt holds); plus, once the order's payment is REFUNDED or
CANCELED, or the order closed unpaid whatever was paid since, ONE settlement credit (`reason=SETTLEMENT`) for what the receipt
still holds and no credit covers (the whole receipt of a returned COD parcel;
the gift-card share of a fully refunded order). Nothing is created until the
receipt is CONFIRMED (it has a MARK and was not canceled): a credit cannot be
linked without it. A refund recorded before the receipt existed needs no
document (nothing was issued to credit). A cancellation before shipment
precedes the receipt only for an order no carrier takes: a courier or locker
order's receipt is issued when its voucher or parcel is created, and a cancel
before the pickup cancels it in myDATA instead (above). After shipment the order is RETURNED, and the
refund (or the COD settlement) is what credits it.

**VAT split.** Where a credit sits on the receipt's VAT rates is fixed when
the money is claimed (`CreditAllocation`). That part of this section is its
own file: [`fiscal-credit-vat-split.md`](fiscal-credit-vat-split.md).

**CancelInvoice** is lawful only for a document that was never used — never
delivered, sent or made available to the customer (Α.1138/2020 annex, «μη χρήση
παραστατικού»; AADE Q&A 2025 §8 Q24); once it has reached the customer the
correction is a credit document. Neither the law nor the API sets a time limit.
Receipts and credits are emailed as soon as AADE registers them, so in practice
a credit document is the tool, except for a receipt with movement indication,
which reaches the customer only when its parcel leaves: an order canceled
before that has it canceled
([`fiscal-movement-receipts.md`](fiscal-movement-receipts.md)). The admin actions ("Cancel receipt in myDATA
(issued in error)", and "Cancel in myDATA" on the Retail Credit Documents list)
do not enforce the "never used" rule yet; the guard is listed in issue #197.
Both are offered only where the platform issues the store's documents
(`MyDataConfig.is_ready`): the receipt's to whoever may change the order, the
credit's to whoever holds `order.change_retailcredit`, STAFF included
(`RetailCreditAdmin.has_cancel_in_mydata_permission`; the register itself
refuses `change`, so a credit document is never edited there). The credit's
action is a detail action on the credit's own page, one credit at a time, never
a changelist bulk action: a cancellation at AADE cannot be undone, so no filter
or "select all" can cancel a batch. It cancels only a credit AADE registered
(it has a MARK) and has not canceled; for any other it queues nothing and says
why. The permission is the role gate alone, because one that failed on the
credit would answer the click with a bare 403. Both cancel actions (the
receipt's and the credit's) confirm through an Unfold dialog first, so the
irreversible `CancelInvoice` runs only on a CSRF-protected POST, never on a
GET of the action link. The task takes one claim per document before it reads
the document again and sends (`order.tasks.mydata.cancel_registered_document`; a
receipt's claim is the one `settle_canceled_receipt` takes, so a staff cancel
and the automatic settle exclude each other): a second click, or a cancel racing
the settle, sends nothing, and one that finds the document already canceled
sends nothing and writes no note. When AADE refuses a cancel, the cancellation
it may hold already (one whose answer was lost) is looked up and recorded
(`service.decide_cancel`). A real refusal leaves an order note. A receipt is not
canceled while a credit or a return receipt of it is in force, and only staff have
another issued in its place: [`fiscal-receipt-canceled.md`](fiscal-receipt-canceled.md).

**A cancel without an answer.** AADE may have made it: a cancel is an act with a mark
of its own, «Σε περίπτωση επιτυχίας η ακύρωση ως πράξη λαμβάνει το δικό της mark το
οποίο επιστρέφεται στον χρήστη και το παραστατικό θεωρείται ακυρωμένο» (REST API
v2.0.2, September 2026, §4.2.5,
[text](https://www.aade.gr/sites/default/files/2026-09/myDATA%20API%20Documentation%20v2.0.2_official_erp_1.pdf)).
A second one does not repeat it. It is refused with error 251, «Το τιμολόγιο με MARK
{mark} δεν μπορεί να ακυρωθεί επειδή έχει ήδη ακυρωθεί» (§7), which does not say the
first one's mark; `RequestTransmittedDocs` lists it. So each document keeps when a
cancel of it was sent that AADE has not answered (`mydata_cancel_unanswered_at`),
written before the call, so a process that stops in it counts too. One that stalls
between the two for longer than a request may take (`MyDataConfig.request_window`) sends
nothing: by then the sweep may have concluded that no cancel was made. An answer decides
the cancel it is about, not an earlier one. The five-minute sweep asks for the rest by
itself (`order.tasks.decide_unanswered_cancel`) and writes what it found in the
order's history. `decide_cancel` has three answers, each a type of its own
(`CancelVerdict`), so no caller can take one for another:

| Answer | When | What follows |
|---|---|---|
| `Canceled` | the listing shows the cancellation; or AADE answered 251 and has listed no mark for `MYDATA_CANCEL_ASK_HOURS` (24): its word is enough, and the row has no cancellation mark | recorded, with the proof in the note |
| `NotCanceled` | the document is listed with no cancellation, no 251 was given, and no cancel can still land (`MyDataConfig.send_window`) | it stands |
| `CancelNotKnown` | anything else: a cancel was sent moments ago, or AADE answered 251 and lists nothing yet | the cancel stays open: nothing acts on the document (below), and the sweep asks again |

A document that AADE does not list for the store's credentials, or credentials that it
refuses, say nothing. The platform asks for `MYDATA_CANCEL_ASK_HOURS` in silence, counted
from the first question that failed (`cancel_asks_failed_since`; an answer clears it, and
one that got no answer at all is not counted), then leaves the document to staff with one
note (`cancel_held_for_staff_at`), out of the sweep. So is the receipt of a canceled
order: its hours do not count from the order's cancel. Staff have two
ways out, and the note names both: press the cancel again once myDATA shows the
document (one that is canceled already is recorded so), or say that it stands, by
"Issue credit documents (myDATA)" on the order ("Record returned parcel (myDATA)" for a
return receipt), which ends the open cancel. A new cancel is always asked about anew.

### Who asks before acting

A cancel is **open** while its document is to be canceled or it is not known what became
of a cancel that was sent (`has_open_cancel`). One question goes before every act,
`open_cancel.why_wait` (`src/order/accounting/open_cancel.py`): `is_deliverable` and
`registered_credits` are the same rule for what a customer may have. Whoever writes
asks under the order's row, and a cancel is written there before it is sent, so an act
either committed first or finds it. When the cancel ends, what waited goes on by itself
(`credit_receipts.go_on_with`): at once where the store issues automatically, by the
sweep for a document that was created and not sent. When it is a receipt that stands, the
emails of its credits go out as well: staff may have said that a credit stands while the
receipt's cancel was still open.

`tests/integration/order/test_open_cancel_places.py` reads these two tables and finds the
functions of the code that act on a document or judge by its state: one that is in
neither table fails it, and so does one of the first that acts while a cancel is open.

| Place | Called by | While a cancel is open |
|---|---|---|
| `credit_documents.create_pending_credits` | every refund, chargeback and close, the registration, the sale put back, `credit_allocation_backfill`, staff's button | no credit is created |
| `mydata._send_credit` | the above, the sweep | a credit that exists is not sent. Withdrawn when its receipt turns out canceled |
| `return_documents.return_receipt_refusal` | the carrier's report, the order's status, staff's button | no return receipt is issued, and staff read why |
| `returns._send_return_receipt` | the above, the sweep | not sent. Withdrawn when its receipt turns out canceled |
| `returns._close_returned_movement` | the above, the sweep | the movement stays open at AADE |
| `receipts.send_invoice_email` | the registration, SHIPPED, "send again" | the receipt is not emailed |
| `credit_receipts.send_credit_email` | the registration, the end of a cancel of the credit or of its receipt, "send again" | the credit is not emailed, whichever of the two the cancel is of |
| `send_again._due` | the order's page | neither email is offered |
| `order_detail.get_has_invoice`, `fulfilment.invoice`, `fulfilment.invoice_download` | the customer | the receipt is not offered for download |
| `kept_goods.refusal` | staff's button, a command that repairs orders | the sale is not put back, so no receipt is replaced or issued again and no credit is withdrawn; a credit's open cancel counts as well |

| Place | Why it does not ask |
|---|---|
| `credit_receipts._settle_canceled_receipt`, `credit_receipts._credit_receipt_instead`, `credit_receipts._release_to_credit`, `mydata.decide_unanswered_cancel`, `mydata._send_cancellation`, `mydata._cancel_at_aade`, `credit_receipts.go_on_with` | they are how a cancel ends: they send it, ask what became of it (`decide_cancel`) and act on the answer |
| `receipt_rules.hold_receipt_for_cancel`, `handlers.settle_receipt_of_canceled_order` | they open one |
| `credit_receipts.issue_pending_credits`, `returns.issue_return_receipt`, `mydata.retry_receipts_with_mydata`, `returns.queue_unfinished_returns`, `handlers.handle_order_shipped` | they queue places of the first table |
| `credit_documents._create_credit`, `return_documents.create_return_receipt`, `kept_goods._credits_in_force`, `kept_goods._is_undone`, `kept_goods._withdraw_the_credit_aade_never_had`, `kept_goods._supersede_the_receipt` | behind a place of the first table |
| `mydata.submit_document_to_mydata`, `mydata.send_invoice_to_mydata`, `receipts.generate_order_invoice`, `receipt_rules.refuse_if_fully_refunded`, `movement.refused_for_its_content`, `movement.receipt_movement`, `movement.sends_without_an_answer`, `movement.send_in_flight`, `return_documents.withdraw_unsent` | about a document that AADE has not registered. Only a registered one is canceled |
| `invoicing._persist_invoice_row` | a new receipt only where the order has none in force |
| `receipt_rules.receipt_refusal`, `receipt_rules.canceled_receipt`, `receipts._set_aside`, `invoicing._note_what_it_leaves` | about a receipt whose cancel ended: it is canceled, or one was |
| `receipts.issue_receipt_for_staff` | only a canceled receipt is replaced. Of a registered one staff read why not, an open cancel included |
| `open_cancel.documents_in_force`, `open_cancel.what_to_cancel_first` | the other way round: what keeps the receipt itself from being canceled. A document whose cancel is open counts as in force |
| `credit_documents._credited_total`, `room.headroom` | a credit whose cancel is open counts as in force, so a receipt is never credited beyond its total |
| `cancel_claim.replaced_receipt` | about a receipt whose sale was put back, which asked |
| `invoicing._rendered_from`, `invoicing.render_specimen_pdf`, `receipt_render.build_context`, `receipt_render.render_credit_pdf` | they print a document and give it to nobody |
| `reversals.reversed_credits`, `reversals.free_reversed`, `receipt_rules.sales_without_receipt`, `movement.flag_a_movement_the_receipt_does_not_cover`, `due.registered_credits`, `returns._receipt_stands` | they only read: a list or a note for staff, or the rule itself |

The models, the AADE channel (`src/order/accounting/mydata/`), the reports, the dashboard
and the admin's own pages define, transport or show the state as it is recorded.

**Invoices (B2B) are not issued by the platform.** From 2.11.2026 AADE decision
Α.1128/2025 art. 1(2) requires 1.1 and 5.1 documents to come from a licensed
provider or AADE's free timologio app; an ERP-issued invoice counts as not
issued (circular Ε.2004/2026). A `document_type=INVOICE` order therefore
produces no `Invoice`, no PDF, no email and no myDATA submission
(`receipt_issuable` refuses it). The checkout still
collects the buyer's company details; the order admin's "Billing / Invoice" tab
shows staff what timologio needs (`OrderAdmin.timologio_summary`: the identity
and the VAT rows of the order, from `src/order/accounting/taxation.py`) and records what
they issued (`Order.timologio_invoice_number` / `_mark`,
`timologio_credit_number` / `_mark`). The order confirmation says an invoice
was *requested* ("Invoice request"), never that one is attached.

**Settled questions** (primary sources in issue #197):
an e-shop needs a ΦΗΜ or a licensed provider for its retail receipts, so the
ERP channel needs a recorded exemption (above); the law sets no deadline for a
retail credit document (the "15th of the next month" rule is for credit
invoices, ΠΟΛ.1003/2014 §11.2.10, and applies to retail only by analogy);
`CancelInvoice` has no time limit, only the "never used" condition.
