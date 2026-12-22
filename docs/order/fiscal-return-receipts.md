# Order system: the receipt of a parcel that came back

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

This is part of §7.4, [`fiscal-mydata.md`](fiscal-mydata.md). It follows the
receipt with movement indication
([`fiscal-movement-receipts.md`](fiscal-movement-receipts.md)): what the store
owes AADE when that receipt's parcel comes back undelivered (#1103).

## What the law asks

Phase B1 of the digital movement starts on 1 January 2027 (Α.1122/2024 art. 4
par. 5, as replaced by Α.1198/2026). Of what starts then, the store has one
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
2027-01-01): Annex Ι has the type switched off until then. A deployment that
tests against the sandbox sets an earlier date.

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
| ACS `returned` with `returned_flag=1` alone, ACS `lost`; BOX NOW `expired`, `accepted_for_return`, `missing`, `lost`, and any scan after one of them that is not a final state | `NOT_BACK` | none yet, and an order note says so |
| BOX NOW `canceled` | `NEVER_LEFT` | none, and staff cannot issue one: BOX NOW cancels a parcel only before the pickup |
| ACS `canceled` | `UNCLEAR` | none by itself: a voucher can be retired before the pickup or on the road, so an order note asks staff to decide |
| anything else | not said | issued when staff mark the order as returned |

- **An order need not be RETURNED.** One canceled while its parcel could not be
  stopped stays CANCELED, and its parcel comes back all the same. The ACS poll
  leaves finished orders alone, except such a one: while its receipt stands in
  myDATA with its movement, it is polled for `RETURNED_PARCEL_WATCH_DAYS` (60)
  after the cancel (`watched_return_q`, `src/shipping_acs/tasks/tracking.py`).
  Staff can also issue its return receipt from the order, which cannot be marked
  as returned.
- **RETURNED does not mean the parcel is back.** BOX NOW's `expired` makes the
  order RETURNED when nobody collected it in time. The receipt waits for
  `returned`, by webhook or by the poll, which asks about an expired parcel
  every `RETURNING_PARCEL_POLL_HOURS` (6) until `RETURNED_PARCEL_WATCH_DAYS` after
  its last event. Staff issue it from the order if it never comes.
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
  AADE registered or may have. The order's action and the cancel task both
  refuse and say to cancel the return receipt first. The two sends share one
  claim (`credit_receipts.receipt_claim_key`), so neither starts while the other runs.
- **A return receipt whose retail receipt was canceled first** is never sent: its
  row is closed as canceled with the code `RECEIPT` and an order note. If an
  earlier send of it went unanswered, its MARK is looked up before that; found,
  it stands, its movement is not asked about, and staff are told to cancel it. One
  AADE said it holds (error 228) is never withdrawn.

## The document

`build_return_xml` (`src/order/accounting/mydata/builder.py`), checked against
the vendored XSD before it is sent like every payload. What a 10.2 takes is
Table 6 of Annex ΙΙ §14.1:

- The receipt's MARK goes in `multipleConnectedMarks` (column 47). A 10.2 takes
  **no** `correlatedInvoices`: column 43 is "-" for it, and the one-to-one link
  belongs to the 10.1 (§15.1.1), whose name «Συσχετιζόμενο» AADE's list denies
  the 10.2 («Μη Συσχετιζόμενο»).
- `receivingNotePurpose` 6, «ΔΠΠ - ΜΗ/ΜΕΡΙΚΗ ΠΑΡΑΔΟΣΗ» (annex 8.24), mandatory on
  the type; `movePurpose` 5, «Επιστροφή» (annex 8.14).
- The goods went from the receipt's delivery address to its dispatch point.
  The parties are the receipt's.
- Every line has its quantity, SKU and name, and no value: VAT category 8,
  classification `category3` with no E3 type (§11.2, and sheet 10.2 of AADE's
  combinations). No currency, payment, dispatch date, `isDeliveryNote` or
  `nonObligatedRecipient`: the table has them "-", or not at all.

It has no PDF (`MyDataRegistration.keeps_pdf`) and is never emailed: it is no
document for the customer. AADE's page of it is linked in its admin.

## When AADE refuses or does not answer

The submission is the one every document goes through
(`service.submit_document`, `tasks.mydata.submit_document_to_mydata`): retried
under the same uid, its MARK looked up after a lost answer, taken up by
`retry_receipts_with_mydata`. A refusal leaves it REJECTED with AADE's code on
the row and in an order note.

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

## Not tested against AADE

No call of this file has been made to AADE: its sandbox needs credentials. Each
open question ends in one of the answers above, never in silence:

- **Whether the 10.2 closes the movement by itself.** The texts do not say. If it
  does, the close answers 826 and the note says so.
- **The shape of the 10.2 beyond the XSD** (the counterpart, `movePurpose` 5, the
  addresses, no currency). A wrong choice is refused with 204, 205 or 273:
  REJECTED, with the code in the notes and on the dashboard.
- **A 10.2 sent again on a later day.** It keeps its issue date. Error 278
  refuses an issue date before today on some types; if this is one, it is
  REJECTED as above.
- **A receipt with movement and no `dispatchTime` or `vehicleNumber` after 1
  January 2027.** They are planned values in the XSD, both optional. A refusal
  shows like any receipt's
  ([`fiscal-movement-receipts.md`](fiscal-movement-receipts.md)).
- **ACS's second step, status 7 with both flags**, is documented but not seen
  yet: the poll used to end at the first. If it does not come, the order keeps
  its note, the dashboard counts the parcel after
  `RETURNING_PARCEL_OVERDUE_DAYS`, and staff record it from the order.
- **What canceling a receipt answers once the courier scanned the parcel.**
  A refusal sends the receipt the credit path, as today.
