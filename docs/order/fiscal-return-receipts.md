# Order system: the receipt of a parcel that came back

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

This is part of §7.4, [`fiscal-mydata.md`](fiscal-mydata.md). It follows the
receipt with movement indication
([`fiscal-movement-receipts.md`](fiscal-movement-receipts.md)): what the store
owes AADE when that receipt's parcel comes back undelivered (#1103).

## What the law asks

Phase B1 of the digital movement (Α.1122/2024 art. 4 par. 5) is compulsory from
1 April 2027: Α.1310/2026 moved it from 1 January, two days before it was to start
([AADE's press release of 30 December 2026](https://www.aade.gr/deltia-typoy-anakoinoseis/deltio-typoy-30122026-1);
the decision itself was not yet in the Government Gazette on 31 December). Until
then sending its data is optional. Of what starts then, the store has one
duty; the courier declares the loading, the transfers and the failed delivery
(Α.1123/2024 art. 4 par. 4: each event is sent by whoever performs it).

Α.1123/2024 Annex ΙΙ §1.2.4.2, as replaced by Α.1233/2026 (ΦΕΚ Β' 6576/
30-10-2026): when the goods are not delivered «ο Εκδότης εκδίδει παραστατικό
ποσοτικής παραλαβής (ΤΠ 10.2) για τα επιστρεφόμενα αποθέματα [...]
συσχετίζοντάς το με το αρχικώς εκδοθέν παραστατικό διακίνησης», and §10 (18)
has the issuer complete the movement. So two calls, in this order:

1. **The return receipt**, a 10.2 through `SendInvoices`
   (`ReturnReceipt`, `src/order/models/return_receipt.py`).
2. **The close of the movement**, `ConfirmDeliveryReturn` (DeliveryNote API
   v2.0.2, §3.2.7; `src/order/accounting/mydata/delivery_return.py`), once the
   10.2 has its MARK. It names the receipt by its AADE QR address, the only
   thing the call takes.

Nothing is issued before `MYDATA_RETURN_RECEIPTS_FROM` (settings/env,
2027-04-01), although AADE takes one earlier: nothing is owed yet, and the courier,
whose report the close of the movement waits for, does not have to send it either.
A deployment that tests against the sandbox sets an earlier date.

## Who owes one

`src/order/accounting/return_documents.py` holds the one rule
(`return_receipt_refusal`). A return receipt is issued for a receipt that AADE
registered **with movement indication** and that is in force, of a store the
platform issues for (`MyDataConfig.is_ready`), whose parcel came back
**undelivered**. How the parcel ended is the carrier's answer
(`ShippingCarrierInterface.parcel_outcome`):

| Carrier's state | Outcome | Return receipt |
|---|---|---|
| ACS `returned` with `returned_flag=1` and `delivery_flag=1`, BOX NOW `returned` | `RETURNED` | issued, whatever the order's status |
| ACS or BOX NOW `delivered` | `DELIVERED` | none |
| ACS `returned` with `returned_flag=1` alone; BOX NOW `accepted_for_return`, a depot scan after `expired`, and any scan after either | `COMING_BACK` | none yet, and an order note says so |
| BOX NOW `expired` (`UNCOLLECTED`); BOX NOW `missing` and `lost` (`LOOKED_FOR`) | the parcel may still arrive ([§5.6](replaced-parcel.md)) | none yet, and an order note says so if staff marked the order as returned |
| BOX NOW `canceled` | `NEVER_LEFT` | none, and staff cannot issue one: BOX NOW cancels a parcel only before the pickup |
| ACS `canceled` | `UNCLEAR` | none by itself: a voucher can be retired before the pickup or on the road, so an order note asks staff to decide |
| anything else | not said | issued when staff mark the order as returned, unless it follows another parcel |

- **An order need not be RETURNED.** One canceled while its parcel could not be
  stopped stays CANCELED, and its parcel comes back all the same. The ACS poll
  leaves finished orders alone, except such a one: while its receipt stands in
  myDATA with its movement, it is polled for `RETURNED_PARCEL_WATCH_DAYS` (60)
  after the cancel (`watched_return_q`, `src/shipping_acs/tasks/tracking.py`).
  Staff can also issue its return receipt from the order, which cannot be marked
  as returned.
- **An order that follows another parcel says nothing of this one**
  ([§5.6](replaced-parcel.md)): that it was delivered or returned is of the parcel
  staff sent in its place. The receipt declared the movement of the first, whose
  carrier alone decides, and the ACS poll follows it for that
  (`watched_replaced_q`). When the other one is of the store's second carrier, the
  first is still the parcel of the carrier the order's provider names
  (`ShippingService.parcel_outcome`; [§5.6](replaced-parcel.md), rows 22 to 26).
- **RETURNED does not mean the parcel is back.** The order is RETURNED once BOX
  NOW has the parcel on its way to the store ([§5.6](replaced-parcel.md)), days
  before it hands it over. The receipt waits for `returned`, by webhook or by
  the poll ([§5.2](shipping-boxnow.md)). Staff issue it from the order if it
  never comes.
- **ACS says `returned` when the parcel turns around**, not when the store has
  it. Its REST manual (April 2026, tracking summary): first `shipment_status` 6,
  «προς επιστροφή», and at the end 7, «όταν παραδοθεί στον αποστολέα μαζί με
  "returned_flag": 1 και "delivery_flag": 1». Production agrees on the first
  step: every return was first reported with status 6, `returned_flag=1` and
  `delivery_flag=0`. The order becomes RETURNED then, as always. Α.1123/2024
  art. 7 par. 6 has the 10.2 issued «κατά την επιστροφή» of the goods, which **we
  read** as their arrival, so it waits for both flags
  (`AcsShipment.is_back_in_store`). The poll goes on for it every
  `RETURNING_PARCEL_POLL_HOURS` (6), for `RETURNED_PARCEL_WATCH_DAYS` after the
  order's last status. A note on the RETURNED order says meanwhile that staff
  can issue the receipt once they have the parcel; an order that was canceled
  has none ([§5.1](shipping-acs.md)).

Three cases have an answer of their own:

- **A return after the delivery** owes none. An order that was ever delivered,
  by its history or by its carrier, moves goods back in another movement than
  the receipt's. The refund's credit document is all it needs. When a carrier
  reports `returned` for an order marked as delivered, an order note asks staff
  to settle the contradiction.
- **Part of a parcel** does not occur. ACS and BOX NOW bring a parcel back
  whole and report no partial delivery, so the return receipt declares every
  good the receipt declared, in the same quantities
  (`Invoice.movement`), a unit refunded since included: a refund takes money
  off, not goods out of the parcel.
- **The credit document (11.4)** is the money side and is untouched. The two
  never wait for each other, may be registered in either order, and neither
  names the other. A refused 10.2 never holds a refund or its credit.

## Once per parcel

The carrier's poll, its webhook, staff marking the order, the receipt's own
registration (the parcel can be back before an outage ends) and its release
from a cancel hold may all ask at once. `create_return_receipt` decides and
writes under the order's row lock, and the constraint
`returnrcpt_one_live_per_receipt` has the database refuse a second row of a
receipt that is not canceled. The number (`RET-YYYY-NNNNNN`,
`ReturnCounter`) is taken in the same transaction, so the platform's
sequence keeps no gap. AADE's view of the series (`MYDATA_RETURN_SERIES_PREFIX`,
`GRVR-2027`) can: it never sees the number of a withdrawn receipt (below). Those
numbers are the rows under Orders → Return Receipts with myDATA status Canceled,
no MARK, and myDATA error code `RECEIPT`.

The carriers send `order_parcel_returned` (`src/order/signals/__init__.py`) when
they record a parcel back; RETURNED itself is read from `order_status_changed`.
With `MYDATA_AUTO_SUBMIT` off nothing is issued by itself: an order note asks
staff to press "Record returned parcel (myDATA)" on the order.

**Owed and never created.** `orders_owing_return_receipt` finds them. The
dashboard's "Returned parcels not recorded in myDATA" counts them, and the order
list filters by them ("Return receipt: Owed to myDATA"):

- a parcel that came back since `MYDATA_RETURN_RECEIPTS_FROM`: by its carrier's
  last event, or by when the order became RETURNED. In a store that issues by
  hand these are the ones to do; in any other, one means that something was missed;
- a parcel that turned around and that its carrier does not report back
  `RETURNING_PARCEL_OVERDUE_DAYS` (10) after its last event. Staff look whether
  the store has it, and record it from the order. One whose last event is more
  than that many days before the duty started is taken as back before it. One
  reported lost or missing is not counted.

A parcel that came back before the duty started gets no return receipt by itself,
whatever asks for one later (the late registration of its receipt). Staff can
still issue it.

## Canceling

- **A return receipt issued in error** is canceled in myDATA from its own page
  ("Cancel in myDATA (issued in error)", `order.tasks.cancel_mydata_return`), by
  the rules of the credit document's cancel. Its cancellation MARK is shown
  there. After that nothing issues another by itself, the carrier's reports
  included: staff do, from the order.
- **The retail receipt cannot be canceled under a live return receipt**, one
  AADE registered or may have, by the rule a credit follows
  ([`fiscal-receipt-canceled.md`](fiscal-receipt-canceled.md)). The order's action and
  the cancel task both refuse and say to cancel the return receipt first. The two
  sends share one claim (`cancel_claim.receipt_claim`), so neither starts while the other runs.
- **A return receipt whose retail receipt was canceled first** is never sent: its
  row is closed as canceled with the code `RECEIPT` and an order note. If an
  earlier send of it went unanswered, its MARK is looked up before that; found,
  it stands, its movement is not asked about, and staff are told to cancel it. One
  AADE said it holds (error 228) is never withdrawn.

## The document

`build_return_xml` (`src/order/accounting/mydata/builder.py`), checked against
the vendored XSD before it is sent like every payload. What a 10.2 takes is
Table 6 of Annex ΙΙ §14.1, less what AADE refuses:

- The receipt's MARK goes in `multipleConnectedMarks` (column 47). A 10.2 takes
  **no** `correlatedInvoices`: column 43 is "-" for it, and the one-to-one link
  belongs to the 10.1 (§15.1.1), whose name «Συσχετιζόμενο» AADE's list denies
  the 10.2 («Μη Συσχετιζόμενο»).
- `receivingNotePurpose` 6, «ΔΠΠ - ΜΗ/ΜΕΡΙΚΗ ΠΑΡΑΔΟΣΗ» (annex 8.24), mandatory on
  the type.
- **No `movePurpose` and no `otherDeliveryNoteHeader`** (why the goods moved, and
  from where to where). The table has both for a 10.2 (columns 18, 17 and 27), but
  AADE refuses each of them on the type (error 205, below).
- The parties are the receipt's, with their names and addresses.
- **The issue date is the day it is sent.** AADE takes a 10.2 on no other (error
  238, below), so one that it never registered is dated anew when it goes later:
  never sent, refused, or unanswered and then not listed under its uid
  (`service.return_issue_date`). The date is part of the uid, so one that may be
  registered keeps its own until a lookup decides. The row's `issue_date` is
  written with the claim of each send, and with its MARK the date and uid that
  AADE registered. Its number and series stay, the series of
  the year the number is from included.
- Every line has its quantity, SKU and name, and no value: VAT category 8,
  classification `category3` with no E3 type (§11.2, and sheet 10.2 of AADE's
  combinations). No currency, payment, dispatch date, `isDeliveryNote` or
  `nonObligatedRecipient`: the table has them "-", or not at all.

It has no PDF (`MyDataRegistration.keeps_pdf`) and is never emailed: it is no
document for the customer. Its admin page links AADE's page of it when AADE gives
one; its test environment gives none for this type.

## When AADE refuses or does not answer

The submission is the one every document goes through
(`service.submit_document`, `tasks.mydata.submit_document_to_mydata`): retried
under the same uid while it may be registered, its MARK looked up after a lost
answer, taken up by `retry_receipts_with_mydata`. A refusal leaves it REJECTED,
with the code of AADE's first error on the row (228 when any of them is) and the
message of every one on the row and in an order note. Two refusals have a rule of their own, because the date
is part of the uid and a second uid would be a second document:

- **238, another day's date.** Nothing is registered under that uid, so the sweep
  sends it again by itself, dated anew (`queue_unfinished_returns`). It is noted
  once.
- **228, AADE holds it.** It is never sent again (`lookup.held_under_its_uid`).
  Pressing "Record returned parcel (myDATA)" only looks its MARK up. Until AADE
  lists it, it stays REJECTED with 228. AADE's message, which names the MARK, is in the
  order's notes.

Closing the movement (`order.tasks.close_returned_movement`) is one call at a
time (a `cache.lock` claim), and its answer is kept on the row
(`movement_close_code`, `movement_close_message`):

| Answer | What happens |
|---|---|
| closed | `movement_closed_at` and AADE's `deliveryReturnMark` |
| 826, completed already | closed too, with a note that says it was closed already |
| 827, 828 | the courier has not declared the failed delivery: asked again every `MYDATA_RETURN_CLOSE_RETRY_HOURS` (6) |
| no answer | retried by the task, then by the sweep |
| the retail receipt was canceled meanwhile (`RECEIPT`) | not asked: staff cancel the return receipt |
| any other code, refused credentials, or no QR address (`NO_QR`) | waits for staff |

A receipt whose row has no QR address (its MARK was recovered from a listing
that carried none) is looked up in `RequestTransmittedDocs` again before each
ask (`lookup.recover_qr_url`). `NO_QR` means that AADE lists none either.

Staff see each answer once in the order's notes. The dashboard's "Returned
parcels to check in myDATA" counts the ones AADE refused, refused credentials
(401, 403) included, and any still unregistered, or with its movement still open,
`MYDATA_RETURN_CLOSE_OVERDUE_HOURS` (24) later
(`ReturnReceiptQuerySet.to_check`). Pressing "Record returned parcel (myDATA)"
again sends or asks again.

## Tested against AADE on 23 December 2026

Sent to AADE's development environment (`mydataapidev.aade.gr`) by the platform's
own builder, service, client and tasks, from a scratch database, with made-up
buyers. The courier's two calls (`RegisterTransfer`, `ConfirmDeliveryOutcome`),
which the platform never makes, were sent by hand: AADE let the issuer's own
account name itself as the carrier.

| What was sent | What AADE answered |
|---|---|
| A 10.2 with `movePurpose` 5 and `otherDeliveryNoteHeader` | refused, 205 twice: `MovePurpose is forbidden for this invoice type`, `otherDeliveryNoteHeader is forbidden for this invoice type` |
| The same without the two | registered: a MARK, and no `qrUrl` (`RequestTransmittedDocs` lists none either) |
| `GetDeliveryNoteStatus` of the receipt after its 10.2 | unchanged: `REGISTERED`, or `FAILED_DELIVERY` when the courier had declared it |
| `ConfirmDeliveryReturn` before the courier took the parcel | 827, `Current status: Registered` |
| The same while it travels | 828, `InTransit` |
| The same after the courier declared outcome `NONE` | closed, with a `deliveryReturnMark`; the status becomes `COMPLETED` |
| The same again | 826 |
| `CancelInvoice` of the receipt after a transfer, and after the failed delivery | refused, 801: `cannot be cancelled because of its current delivery status: InTransit` (`FailedDelivery`) |
| `CancelInvoice` of a 10.2, its movement closed | canceled |
| A 10.2 issued the day before | refused, 238: `IssueDate is invalid, it must be equal with current date` |
| The same with `transmissionFailure` 3 | registered with its date |
| That one again, without `transmissionFailure` | refused with both, in this order: 228, naming the MARK it has, and 238 |
| An 11.4 issued the day before | registered: only the 10.2 has the rule |
| An 11.1 with movement, no `dispatchTime` and no `vehicleNumber` | registered |

What follows from it:

- **The 10.2 does not close the movement.** `ConfirmDeliveryReturn` is needed
  beside it, in either order with the courier's report, and only that report makes
  it possible.
- **A receipt whose parcel the courier took is never canceled.** AADE's 801 sends
  it the credit path
  ([`fiscal-movement-receipts.md`](fiscal-movement-receipts.md)).
- **A late 10.2 is dated anew, not sent with `transmissionFailure`.** AADE takes
  both, but that indication is for a movement document issued while the connection
  was lost (Α.1233/2026 annex §12.1). A 10.2 can also be late because AADE refused
  it or because its worker stopped, and none of those is a loss of connection.

## To test again from 1 April 2027

Phase B1 becomes compulsory that day, and AADE may check more, or other, elements from then.
Two answers above are to be asked for again: an 11.1 with movement and no
`dispatchTime` or `vehicleNumber` (planned values, both optional in the XSD), and
a 10.2 without `movePurpose` and addresses, which the law's table has.

1. On a development machine, never against a cluster, migrate a database of its own
   with one store. Give the store AADE's **development** credentials
   (`Tenant.mydata_user_id`, `mydata_subscription_key`) without printing them, and
   set `MYDATA_ENABLED`, `MYDATA_ENVIRONMENT` `dev`, `INVOICE_SELLER_VAT_ID` (the
   credentials' own ΑΦΜ), `INVOICE_SELLER_NAME` and the four `MYDATA_LOADING_*`.
2. Set series prefixes nobody else uses (`MYDATA_INVOICE_SERIES_PREFIX`,
   `MYDATA_RETURN_SERIES_PREFIX`). The demo store issues under the same ΑΦΜ, and a
   new database numbers from 1, so the default prefixes repeat its documents (228).
3. Take one paid ACS order with a voucher and a made-up buyer. In a shell, inside
   the store's `tenant_context`, call each task's `run` (calling the task itself
   moves to the `public` schema):

   ```python
   config = load_config()
   assert config.base_url == "https://mydataapidev.aade.gr"
   generate_order_invoice.run(order.pk)
   send_invoice_to_mydata.run(order.pk)  # the 11.1
   Order.objects.filter(pk=order.pk).update(status=OrderStatus.RETURNED)
   receipt = create_return_receipt(order.pk, by_staff=True)
   send_return_receipt_to_mydata.run(receipt.pk)  # the 10.2
   close_returned_movement.run(receipt.pk)  # 827: no courier took it
   ```

4. Expected: the 11.1 and the 10.2 CONFIRMED with a MARK, and
   `waiting_for_the_courier`. A refusal is on the row (`mydata_error_code`,
   `mydata_error_message`) and in an order note. Change the builder to match, with the answer as the test's, and date
   the result here. Then drop the database.

## Not seen yet

- **ACS's second step, status 7 with both flags**, is documented but not seen
  yet: the poll used to end at the first. If it does not come, the order keeps
  its note, the dashboard counts the parcel after
  `RETURNING_PARCEL_OVERDUE_DAYS`, and staff record it from the order.
