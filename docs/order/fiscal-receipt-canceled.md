# Order system: a receipt canceled in myDATA, and the one that takes its place

> Part of [Order / Payment / Shipping / Notification System](index.md), which maps every topic to its file
> and says which file holds each § number used here.

## 7.4 (continued) Canceling a receipt that has other documents, and issuing another

How a cancel is sent, and what waits while its answer is out, is in
[`fiscal-mydata.md`](fiscal-mydata.md) ("CancelInvoice"). This page says what has to
be canceled before the receipt (#1507) and what comes after it (#1508).

### What is canceled first

"Cancel receipt in myDATA (issued in error)" on the order. A document "of" a receipt
is a credit (11.4) or a return receipt (10.2) that names it. One rule for both:
`open_cancel.in_force_of`.

| # | A document of the receipt | The receipt |
|---|---|---|
| C1 | none | is canceled |
| C2 | registered in myDATA | is not: that one is canceled first. All that are in force are named |
| C3 | registered, and a cancel of it has no answer yet | is not |
| C4 | AADE may hold it: its send has no answer, or AADE said that it holds it (228) and its MARK was not found | is not: it is not known whether there is something to cancel first. The refusal says whether the platform asks again by itself |
| C5 | AADE never had it: never sent, or refused | is canceled, and that document is withdrawn with it (`credit_receipts.go_on_with`): closed as canceled, its number used |
| C6 | canceled | is canceled |
| C7 | a credit that is being sent at this moment | only one of the two reaches AADE |

A receipt that the platform cancels by itself, because its order was canceled before
the pickup (`credit_receipts.settle_canceled_receipt`), follows the same rule: with a
document in force it stands, and goes the credit path.

The button says it before it queues anything. The task judges again, because the
state may have changed since, and writes the refusal in the order's history.

**C7.** The two exclude each other through the order's row. A cancel looks for documents
in force and writes that it is sent in one transaction (`persist_cancel_intent`). The
send of a credit or of a return receipt looks for an open cancel and writes that it is
sent in one transaction too (`persist_submission_intent`,
`SendClaim.RECEIPT_CANCELING`). Nothing is sent to AADE while the row is locked.

**C4, error 228 with no MARK found.** The platform does not ask again by itself. The
note says where staff look for the document, and which button looks for its MARK again
once myDATA shows it (`open_cancel.held_without_a_mark`).

### Which receipt an act is about

An order can have a second receipt once the first was canceled, so an act that waits (a
queued task, a retry, a window left open) may find another in force than the one it was
asked about.

| The act | What it goes by |
|---|---|
| cancel in myDATA: the button and `cancel_mydata_invoice` | the receipt the window named. The window posts its id, the task carries it, and neither touches another |
| "Issue credit documents", which may say that a receipt left to staff stands | the receipt the window named, judged under the order's lock |
| `cancel_mydata_credit`, `cancel_mydata_return`, `send_credit_to_mydata`, `send_credit_email`, `send_return_receipt_to_mydata`, `close_returned_movement`, `decide_unanswered_cancel` | the document's own id |
| `settle_canceled_receipt` | the receipt that the order's cancel set aside, by its mark on the row |
| `issue_pending_credits` | the receipt in force, under the lock: it is credited only for what went back after it was issued |
| `generate_order_invoice` | issues one only where none is in force, and never replaces one |
| `send_invoice_to_mydata`, "Send receipt to myDATA" | the receipt in force, which is owed its registration. A canceled one is refused |
| `send_invoice_email` | the receipt in force, once: setting the old one aside starts its mark over, and a "send again" of the old one finds nothing to take |
| `issue_return_receipt` | the receipt in force, and only while it declares the movement of the parcel that came back |
| "Regenerate receipt" | the receipt in force: the same number and figures |

### What the order's history says after it

| The sale | The note (`receipt_rules.left_to_document`) |
|---|---|
| can have another receipt | press "Issue receipt (myDATA)", if the sale took place. The new one is for what the store keeps: what was paid back is taken off it and needs no credit document |
| cannot (I4 to I7 below) | that no other is issued, and why |

### Another receipt

"Issue receipt (myDATA)" on the order (`receipts.issue_receipt_for_staff`). **Only a
person replaces a receipt that a person canceled.** Shipping, a voucher, a payment and
the sweeps are refused by `receipt_rules.receipt_refusal`: they would undo what staff did.

| # | The order | Its receipt | Asked by | What happens |
|---|---|---|---|---|
| I1 | shipped, delivered, completed or returned | canceled | staff | it is set aside (`Invoice.superseded_at`), another is issued, registered and emailed |
| I2 | any | canceled | anything else | nothing |
| I3 | refunded in part, the credit canceled as well | canceled | staff | the new one is net of the refund. No credit follows |
| I4 | refunded in full | canceled | staff | refused: no sale is left to document |
| I5 | canceled or refunded, by its status | canceled | staff | refused |
| I6 | closed unpaid, its parcel back | canceled | staff | refused: no sale took place |
| I7 | any | canceled, and a document of it is in force | staff | refused, naming it (C2, C4). A receipt canceled before #1507 may be so: the new one leaves out the refund, and the credit would take it off again |
| I8 | any | registered | staff | "has a receipt already" |
| I9 | any | registered, a cancel of it is open | staff | refused until AADE's answer is known |
| I10 | shipped | not registered | staff | the same one is sent again |
| I11 | with a refund that is not decided | canceled | staff | set aside, and "deferred": `allocate_credit_sources` issues the new one once the refund is |
| I12 | before the pickup, its voucher live | canceled | staff | the new one declares the movement |
| I13 | its parcel has left | canceled | staff | the new one declares none (`movement._goods_left_under_another`) |
| I14 | its sale was put back ([kept goods](kept-goods.md)) | canceled | staff | as I1 |
| I15 | any | canceled | two at once | one new receipt, one number |

What the new receipt leaves unsaid (I13: the movement, and the VAT period when the
parcel left in an earlier month) is noted when it is issued, not at the press: one
that waited (I11) is judged by what is true then (`invoicing._note_what_it_leaves`).

The button says "Scheduled" only when a receipt is on its way. All is judged and
written under the order's lock, the setting aside included, so the second of two finds
the first one's work.

### Which orders are on staff's list

Nothing replaces a canceled receipt by itself, so the store is told that a sale has
none: the dashboard's "Sales without a receipt" and the order list's "Refund books"
filter, "Sale without a receipt". Both read `receipt_rules.sales_without_receipt`.
It holds a sale whose receipt was canceled, one put back without a receipt
([kept goods](kept-goods.md)), and one whose first receipt failed for good,
**when "Issue receipt (myDATA)" issues it**. The
list and the button judge by one function (`receipt_rules._refusal`) and one reading of
what is in force (`open_cancel.documents_in_force`).

A first receipt that nobody has requested stays off the list. Otherwise a store
that issues by hand would see every order here as soon as it ships. The turnover report
names those of each month ("Parcels whose receipt is from a later month, or that have
none", [turnover-report.md](../turnover-report.md)).

L1 to L9 describe canceled receipts. L5 and L10 also apply before the first receipt.

| # | The order | On the list | Why |
|---|---|---|---|
| L1 | delivered or completed | yes | the sale stands |
| L2 | shipped | yes | the receipt is due from the start of the shipment, not from the delivery |
| L3 | returned | yes, until all of its money went back | the parcel came back, and the store still holds the money. The sale is undone by giving it back. What is left after a refund in part (the shipping, for one) is a sale that owes its receipt |
| L4 | refunded in part, the credit canceled as well | yes | the new receipt is for the rest (I3) |
| L5 | refunded in full (also when the provider captured a cent less than the price and settled the order; a smaller part payment given back is not the whole), closed unpaid, canceled, or refunded by its status | no | no sale is left to document (I4 to I6) |
| L6 | a credit or a return receipt of the canceled one is in force | no, until that one is canceled | the button refuses and names it (I7). Since #1507 a receipt cannot be canceled before them, so only one canceled earlier can be so |
| L7 | waits for a refund that is not decided (I11) | no, once staff pressed | the press moves it to "Receipt waiting for a refund", and the receipt is issued by itself |
| L8 | before pickup (I12) | yes, while the voucher is live and the button can issue a receipt with movement | the order still ships, nothing is owed online and the store has a dispatch point. A canceled ACS voucher or BOX NOW parcel keeps its number but no longer qualifies |
| L9 | was set aside for another, which is not issued (the task failed for good) | yes | the sale still has none, and a second press issues it |
| L10 | of a store whose receipts the platform does not issue | no | the store issues them itself |
| L11 | first receipt failed for good, no receipt row | yes, while the sale stands and the button can issue it | the worker marked the order. A cancellation or a full refund before issue keeps it off the list (L5) |
| L12 | first receipt still retrying, or never requested | no | no final failure |
| L13 | receipt row created but its PDF failed | no | the same receipt needs rendering, not another number |
| L14 | first receipt waiting for a refund | no | the refund list takes precedence, as in L7 |

When generation fails and no retry follows, `generate_order_invoice` raises. Celery stores the failure
([task results](../celery-results.md)). The worker takes the order lock and sets
`metadata["receipt_failed"]` only if no receipt is in force. A failure to write the
mark also raises. A worker killed at the hard time limit (`CELERY_TASK_TIME_LIMIT`)
stores its failure but cannot mark the order. A second copy failing cannot erase `receipt_deferred` or stop
`allocate_credit_sources` from asking again. Creating the receipt clears both marks
under that lock in the same transaction, before rendering the PDF.

The dashboard asks on every page that is not in its cache. One query looks for
candidates, and the settings are read only when there is one. The queries are as many for
one order as for a hundred.

### An order that closed unpaid

Its parcel came back, or it was canceled, with nothing paid: no sale took place, so it
gets no first receipt either, whoever asks (`receipt_rules._refused_by_the_order`, asked
again under the order's lock). Staff, a task that shipping queued and that runs late, and
the sweep of the receipts that waited for a refund all go through it.

| # | The order | Its first receipt |
|---|---|---|
| U1 | on its way, paid or not | is issued |
| U2 | returned, paid online | is issued: what the store still holds is owed one (L3) |
| U3 | returned or canceled, closed unpaid | is not. Staff read why |
| U4 | U3, and the courier's cash came after | is not: the money is owed back, until staff put the sale back |
| U5 | U4, its sale put back ([kept goods](kept-goods.md)) | is issued |
| U6 | closed unpaid while the receipt was being issued | is not |
| U7 | U3, with a receipt from before the close that myDATA has not registered | exists already: it is sent, and the close is credited on it |

### Why, from the texts

Read on 28 December 2026.

- **A document is canceled only if it was never used, and a used one is credited.**
  AADE's handbook of questions and answers 2025, printed p. 178, question 24, asks of
  the canceling *document*: «Πότε εκδίδεται ειδικό ακυρωτικό στοιχείο;». The answer:
  «Εκδίδεται στην περίπτωση που δεν έχει γίνει χρήση του παραστατικού πώλησης, δηλαδή
  δεν έχει παραδοθεί αυτό στον αντισυμβαλλόμενο. Στην περίπτωση που έχει γίνει χρήση
  του παραστατικού πώλησης εκδίδεται πιστωτικό τιμολόγιο»
  ([text](https://www.aade.gr/sites/default/files/2025-06/egxeiridio_erotiseis_apantiseis_forologias_2025.pdf)).
  Α.1138/2020 lists the act that myDATA takes in the same words: «Ακύρωση Παραστατικών
  Οντότητας (μη χρήση παραστατικού)» ([text](https://www.aade.gr/sites/default/files/2023-01/A.1138_2020_kwdikopoi_me_1188_2022.pdf)).
  **Our reading** is that the answer holds for `CancelInvoice` as well, which issues no
  document of its own: neither text says so of the method by name.
- **A refund does not forbid it; use does.** No text we found speaks of a receipt with
  a refund. **Our reading:** the condition is asked of each document. A customer who was
  given the receipt or the credit has used it, so neither is canceled, and the two are
  right as they stand: the credit is the correction the law names. The refusal of C2
  says so. If neither was given (both were issued in error and seen before their
  email), each may be canceled, the credit first.
- **The platform does not enforce it.** It emails a document as soon as AADE registers
  it, so an ordinary receipt was nearly always given. The dialog says "never used", and
  staff decide.
- **The sale then owes a receipt.** ν.4308/2014 art. 12 par. 7 has the store make sure
  «ότι εκδίδεται στοιχείο λιανικής πώλησης […] για κάθε σχετική πώληση»
  ([text](https://www.lawspot.gr/nomikes-plirofories/nomothesia/n-4308-2014/arthro-12-nomos-4308-2014-ekdidomena-stoiheia-gia-lianiki)).
  It is due "at the delivery or the start of the shipment" (art. 13(α),
  [fiscal-mydata.md](fiscal-mydata.md)), so a shipped order owes it (L2). A return does
  not take the sale away: art. 12 par. 4 has a credit issued «στην περίπτωση εκπτώσεων ή
  επιστροφών», which corrects a receipt. **Our reading** is that a returned order whose
  money is not all back owes one for what the store keeps (L3).
- **Its amount, day, movement and VAT** follow what [kept goods](kept-goods.md) found
  ("Why, from the texts"):
  - it is for the consideration the store keeps, so a refund made before it is netted;
  - it carries the day it is issued. Issued after the time of art. 13(α) it is late, and
    still owed;
  - it declares no movement once the parcel left. Α.1123/2024 has the receipt with
    movement issued «πριν την έναρξη αυτής», and AADE refuses a past `dispatchDate`
    (error 280). The movement then stands on no document, and the order's note says so;
  - the VAT belongs to the day the parcel left (ν.5144/2024 art. 21 par. 1). When that
    was in an earlier month, the note tells the store to leave the VAT of the new receipt
    out of the return of its own period and to keep the sale's in the return of the period
    the parcel left. **Our reading**, as there.

### The reports

`order.reporting.month_edges` takes the receipt of a parcel to be the first that is not
canceled, so the one in force. If it is of a later month than the parcel, both months
name it ([turnover-report.md](../turnover-report.md), "Receipts and months").

Tests: `tests/integration/order/test_receipt_cancel_and_reissue.py` (each names its rows),
`test_receipt_cancel_race.py` (C7, I15 and L11, on two connections),
`test_no_receipt_for_an_unpaid_return.py` (U1 to U7) and
`test_sales_without_receipt.py` (L1 to L14, including worker retries and final failures).
