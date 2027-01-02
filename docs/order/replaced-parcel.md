# Order system: what a report on a parcel does to its order

> Part of [Order / Payment / Shipping / Notification System](index.md), which maps every topic to its file
> and says which file holds each § number used here.

## 5.6 What a courier's report does to an order

`shipping.parcel_reports` is the one path of both couriers. A report moves an
order only when it ends the parcel's way to the customer (the first part), and
only while the order follows that parcel (the second).

### Which reports end a parcel's way

Each courier says in its own words how a parcel stands; its adapter turns that
into one `ParcelOutcome`, and `ORDER_STATUS_OF_OUTCOME` turns the outcome into
the order's status. **An order is RETURNED only by a report after which its
customer cannot get the parcel any more**: its payment is closed with it, and no
later report takes it out of there. Only staff do, with "The customer kept the
goods" ([§7.4](kept-goods.md)).

| Report | Outcome | Ends its way | Order | Staff | Customer reads |
|---|---|---|---|---|---|
| BOX NOW `delivered`; ACS `delivery_flag` 1 without `returned_flag` | `DELIVERED` | yes | DELIVERED, COMPLETED once paid | nothing | the "delivered" email |
| BOX NOW `returned`; ACS status 7, both flags | `RETURNED` | yes | RETURNED; a payment still PENDING becomes CANCELED | the return receipt ([§7.4](fiscal-return-receipts.md)) | the email below, unless an earlier report sent it |
| BOX NOW `accepted-for-return`, a depot scan after `expired`, and any scan after either; ACS status 6 (`returned_flag` alone) | `COMING_BACK` | yes | as above | nothing | "Your parcel was not delivered, so it goes back to the store", once |
| BOX NOW `expired`, and a scan after it that is not the depot's | `UNCOLLECTED` | **no** | as it was; one that had not shipped becomes SHIPPED, and its customer is not told | a note, and follow-up ([§2.3](state-machines.md)) | nothing from the store: BOX NOW reminds them |
| BOX NOW `missing`, `lost` | `LOOKED_FOR` | **no** | as it was | a note, and follow-up | nothing |
| any scan after `missing` or `lost` | none: found | no | goes on | nothing | as of any parcel |
| BOX NOW `canceled` | `NEVER_LEFT` | - | as it was ([§2.1](state-machines.md)) | follow-up | nothing |
| ACS voucher canceled | `UNCLEAR` | - | an open one is canceled ([§5.1](shipping-acs.md)) | - | the "canceled" email |

What the couriers' own documents say (read on 2026-12-27: BOX NOW's
Webhook-Based Parcel Tracking Guide v1.4.6 and API Manual v7.2, the latest
it publishes; ACS's REST manual of April 2026):

- **`expired`**: "Parcel has expired and will return to the sender". Not at once:
  by BOX NOW's terms (boxnow.gr, `terms-of-use-for-shipping-services`) the time at
  the locker is then renewed, «ο χρόνος παραμονής ανανεώνεται αυτομάτως για 24
  ώρες», and only when that has passed does the parcel go to BOX NOW's premises
  and back to the sender. So the customer may still collect it, and the scan of
  the depot is the report that says they cannot.
- **`missing`**: "BOX NOW pickup courier was unable to obtain the parcel".
  **`lost`** and `missing` both read "To be found" («Προς εντοπισμό») on BOX NOW's
  own tracking page: neither is an end. The order stays open until BOX NOW finds the parcel or staff decide.
- **`accepted-for-return`**: "Parcel has been accepted from customer and will be
  returned to the sender". **`returned`**: "Parcel has been returned to the
  sender".
- **ACS** turns a parcel around ten days after it could not be delivered:
  «αρχικά θα υπάρχει shipment_status 6 – προς επιστροφή και στο τέλος
  shipment_status 7 όταν παραδοθεί στον αποστολέα μαζί με "returned_flag": 1 και
  "delivery_flag": 1» (p. 20). It has no report of a parcel out of time that can
  still be collected, and none of a lost one.

**What the customer of a returned order reads** goes by what the courier says of the
parcel the order follows (`followed_parcel_outcome`, `_NOT_DELIVERED` in
`src/order/emails/customer.py`), not by the status alone, because staff can mark an
order as returned too:

| The parcel | The email |
|---|---|
| on its way back, or back | it was not delivered, so it goes back to the store |
| out of time (`UNCOLLECTED`), and staff gave up on it | it was not collected in time |
| missing or lost (`LOOKED_FOR`), and staff gave up on it | the courier cannot find it, so it was not delivered |
| delivered, also once before (the customer sends it back by the same parcel), or none that a courier of ours reports on | the status's own text: the return was received |

A report that comes late counts for what it explains: `expired` that arrives
after the depot scan that followed it returns the order. A parcel that was
delivered or is coming back is not changed by an older report; one that is late,
missing, lost or canceled still is. The cash of a late `delivered` is booked all
the same (row 12).

**Orders returned too early.** The releases before #1482 returned an order at
`expired`, `missing` and `lost`. `manage.py repair_early_returns` finds those
whose parcel was then delivered. It books the cash the courier collected, unless
the ledger has it, and takes the one way out of an order that closed unpaid,
["The customer kept the goods"](kept-goods.md), with the courier's record for a
person's word: the receipt, the turnover, the payment, the status and the stock
are what that step makes them. The dry run says each of these for each order;
`--apply` does them.

- It leaves an order alone, and says why. Nothing of it is booked then: that is for
  `book_collected_cash`, with its note and its alert. It is listed again at every
  run, until a person settled it.
  - **Staff put units back into stock that no refund by lines names**
    (`KeptSale.unclear`). The courier's record proves the delivery, not that the goods
    stayed: they may have been brought back, and the cash handed over outside the
    platform. The order's page asks, once the ledger holds the cash: until
    `book_collected_cash --apply` it offers neither the step nor the refund, and the
    line says so.
  - **It was paid before it was returned**, online for one, so it never closed unpaid:
    its payment, receipt, stock and turnover were never taken back. Only its status is
    wrong, and nothing changes that one. It is not refunded for it, and the points it
    would have earned are given by hand. When staff restocked units or gave money back
    since, the line names both: staff find out from the customer whether they have the
    goods, and finish what is left. One who has them and was refunded in full has the
    payment too: staff ask for the goods or the payment, unless the courier collected
    cash for them since. That is what they paid, and staff put the sale back once it is
    booked ([§7.4](kept-goods.md)).
  - The step refuses it ([R1 to R9](kept-goods.md): cash that was paid back, a return
    receipt in force), it follows another parcel by now, or the ledger has the cash for
    another order.
- **The customer still believes the order was returned.** They were told so when it
  closed, and the repair emails nothing but a new receipt. The order's note gives the
  day and says that nobody has told them otherwise: the store may want to write to
  them. The log of the emails says it (`EmailLog`): an order whose email was skipped,
  failed or bounced has no such sentence.
- **Run it before `book_collected_cash`**, which would book the same cash as owed
  back and ask staff to refund it. Run after it, it does the same.
- An order that fails is left as it was, reported at the end, and keeps no other
  order or store from its turn.

### When the order follows another parcel

A voucher its courier would not cancel any more (on ACS's pickup list, a BOX
NOW parcel on its way or lost) can be replaced: staff write the number of
another parcel on the order ([§5](shipping.md)). The courier goes on reporting
on the first one. Below, **A** is the parcel of the shipment and **B** the
number the order follows instead.

**The rule**: a report on a parcel moves its order only while the order follows that parcel
(`shipping.followed_parcel.order_follows`). It does when the order's number is one of the shipment's
(ACS's children of a multipart voucher included), and when it has none to
follow: empty, or of a canceled voucher (`order.couriers.parcel_number`).
Otherwise the report stays on the shipment, and staff read it in a note on the
order, once for each outcome. **Money is not a report on a parcel**: cash a
courier collected paid for the order, whichever parcel it came with.

**A is followed to its end**, whatever becomes of the order. ACS's poll leaves
finished orders alone, except those that follow another parcel: it asks about A
until A ends, or until ACS has said nothing new of it, neither an event nor a change
of its summary (`AcsShipment.summary_changed_at`), for
`RETURNED_PARCEL_WATCH_DAYS` (`watched_replaced_q`,
`src/shipping_acs/tasks/tracking.py`). BOX NOW's poll never looked at the order.

#### A's reports, while the order follows B

The payment column is the payment status after the report. "As it was" is
PENDING for cash on delivery and COMPLETED for an order paid online.

| # | A | Courier | Order was | Order becomes | Payment | Staff note | Customer hears |
|---|---|---|---|---|---|---|---|
| 1 | on its way, at the locker, out for delivery | both | PROCESSING, SHIPPED | as it was | as it was | none | nothing |
| 2 | delivered, paid online | both | SHIPPED, DELIVERED, COMPLETED | as it was | COMPLETED | delivered | nothing |
| 3 | delivered, cash on delivery | ACS | SHIPPED, DELIVERED | as it was | PENDING until the payout of A, or until staff record B's cash (row 19) | delivered | nothing |
| 4 | delivered, cash on delivery | BOX NOW | SHIPPED | SHIPPED | COMPLETED | delivered; cash | nothing |
| 5 | delivered, cash on delivery | BOX NOW | DELIVERED | COMPLETED | COMPLETED | delivered; cash | nothing |
| 6 | its cash paid out | ACS | SHIPPED | SHIPPED | COMPLETED | cash | nothing |
| 7 | its cash paid out | ACS | DELIVERED | COMPLETED | COMPLETED | cash | nothing |
| 8 | on its way back | both | SHIPPED, DELIVERED, COMPLETED | as it was | as it was | not delivered | nothing |
| 8a | out of time, missing or lost | BOX NOW | SHIPPED, DELIVERED, COMPLETED | as it was | as it was | none: it may still arrive | nothing |
| 9 | back in the store | both | SHIPPED, DELIVERED, COMPLETED | as it was | as it was | back | nothing |
| 10 | canceled | both | PROCESSING, SHIPPED | as it was | as it was | none: staff did it | nothing |

- **Rows 4 to 7, what the cash means.** The locker takes the money before it
  opens, and ACS pays out only what it collected: the customer paid. The order
  is paid, with a ledger row under A's number, and the note says that B must
  collect nothing. An order that is DELIVERED and now paid is COMPLETED, as any.
- **Row 9, myDATA.** The return receipt (10.2) is about the movement the receipt
  declared, which was A's, so A's courier alone says whether it is owed. That
  the order was delivered or returned is said of B
  ([§7.4](fiscal-return-receipts.md)), also when B has a shipment of its own
  (rows 22 to 26).
- **Stock.** The order took its goods off the stock once. With A lost, or kept by
  its customer, and B sent, two units left the store and one was counted: staff
  take the second off by hand, on the product.

#### A's cash, whatever the order follows

| # | The order when the courier's proof arrives | Payment | Ledger | Staff |
|---|---|---|---|---|
| 11 | payment PENDING, PROCESSING or FAILED | COMPLETED | a row | the note above, only when it follows B |
| 12 | closed unpaid (RETURNED or CANCELED, payment CANCELED) | CANCELED | a row | a note, `ops.payment_after_cancel` and the "Closed orders to refund" list until it has gone back |
| 13 | paid in cash already, by another parcel | as it was | a second row | the overcharge alert ([§7.3](payment-ledger.md)) |
| 13a | paid another way: its ledger has a card payment or a bank transfer, still held or given back | as it was | a second row | the overcharge alert |
| 14 | this very collection is recorded already, or the order is paid with nothing on its ledger | as it was | nothing new | nothing |
| 21 | whatever it is, and the collection is on another order's ledger | as it was | nothing new | a note that names the other order |

- **Row 12** is how a replaced parcel usually ends: the customer gets A after
  all and refuses B, the order is RETURNED and its payment closed, and ACS pays
  A's cash out days later. Closing took the sale back from the turnover and gave
  a canceled order's coupon back, and money that comes later redoes none of it:
  the payment stays closed. From the close on the order is for nothing
  (`order.closed_unpaid.had_closed_unpaid`), so the money is owed back, like a
  late online payment. The close credited the whole receipt, so the refund, and
  a gift card given back with it, owes no credit of its own
  ([VAT split](fiscal-credit-vat-split.md)).
- **When the customer kept A, the sale did happen.** The note tells staff not
  to refund it and names the step that puts the sale back, with a new receipt
  ([§7.4, kept goods](kept-goods.md)). To keep it from coming to this, the
  question before "Returned" names the parcel its courier delivered.
- **The booking, the note and the alert are one transaction**
  (`record_collected_cash`): a collection is booked once, so what follows it
  could not be made up for.
- **Row 11** is an order whose payment is not settled yet, one whose card was
  declined and that staff sent for cash instead among them (#1555).
- **Row 13a** is an order that was paid by card and then sent for cash, its card
  payment refunded or not (#1555). The cash is booked, the payment status stays, and
  what the order then holds above what it is still for is the alert's amount; giving
  that back owes no credit of its own. What was refunded is credited on the receipt
  and out of the turnover, and the cash does not bring it back by itself. After a full
  refund the order is for nothing: the alert then says to ask before refunding, since a
  customer who kept the goods paid for them with that cash, and names the step that
  puts the sale back, "The customer kept the goods" ([§7.4](kept-goods.md)). After a
  part refund the rest of the sale stands as it is. A payment that a lost dispute took
  back leaves room for the cash, so the order holds nothing too much and there is no
  alert. An order that only a payment of another amount had come for was never paid,
  given back or not: it is row 11, and the cash pays the whole of it
  ([§7.3](payment-ledger.md)).
- **Row 14** is told by the number: a collection is recorded under its parcel's.
  The orders whose cash came before the ledger have theirs under it too, since
  `order` migration `0145` ([§7.3](payment-ledger.md)), so ACS's payout of those
  days read again (`reconcile_acs_cod --days N`) books nothing. An order paid with
  no payment on its ledger (recorded by hand, or a capture that never reached it) is
  left as it is: this may be the very money that paid it. A bank transfer on the
  ledger is other money: staff cannot confirm one while the courier's cash is still
  to come, because ACS pays the store by transfer too.
- **Row 21** should not happen: a number is one parcel's, and one parcel's cash
  pays one order. Which of the two orders it belongs to is a person's call, so it is
  refused (`CashSettlement.ANOTHER_ORDERS`), also when the other order's row arrives
  between the look and the insert. The note on the order says so for either courier.
  ACS's payout then waits among those that match no shipment, whether the nightly
  run or `book_collected_cash` met it (the nightly run also sends their email), and
  "Record COD received outside ACS" says so on the screen and records nothing. BOX
  NOW has no payouts to list: besides the note, the platform's log gets an ERROR
  line; no email is sent, and no list has the order.
- An amount of zero is no money: no row, no note.
- BOX NOW's proof is the delivery, so it counts also when staff pressed
  "Delivered" before BOX NOW reported it.

#### A and B both have a shipment

A is the order's own parcel: of the courier its provider names, whose shipment the
receipt was built from. The provider cannot change while a courier has a live voucher
(`order.edit_rules`), so B beside it changes nothing. One function answers for the
issuer and for the dashboard's list (`ShippingService.parcel_outcome`,
`parcel_outcome_q`).

| # | A | B, which the order follows | Return receipt (10.2) |
|---|---|---|---|
| 22 | delivered | back in the store | none |
| 23 | back in the store | delivered | issued |
| 24 | on its way | back in the store | none until A is back |
| 25 | on its way back | delivered | none until A is back |
| 26 | canceled | back in the store | issued: the goods left with B, under the same receipt |

The receipt goes by the order's own parcel; what the customer waits for is the one it
follows. So the follow-up list and the note of a late parcel are about B
(`followed_parcel.followed_parcel_outcome_q`, the form of `order_follows` for a list),
and a late A that B replaced asks nobody.

#### The order follows A, or no number

| # | The order's number | A | Order | Payment |
|---|---|---|---|---|
| 15 | A's own, a child voucher of A's, none, or a canceled voucher's | delivered | DELIVERED (COMPLETED once paid) | as today |
| 16 | the same | on its way back, or back | RETURNED | PENDING becomes CANCELED |
| 16a | the same | out of time, missing or lost | as it was | as it was |
| 17 | the same | on its way | SHIPPED, from PENDING or PROCESSING | as it was |

#### A's number is written again

| # | The order's number, until now B's, becomes | A, as last reported | Order | Payment |
|---|---|---|---|---|
| 20 | A's own, a child voucher of A's, none, or a canceled voucher's | delivered, on its way back, back, late or on its way | as rows 15 to 17 say | as rows 15 to 17 say |

A courier reports an end once, so nothing more would come to move the order.
Whoever writes the number queues `catch_up_order_with_its_parcel`, which applies
A's last report as if it came now (`ShippingCarrierInterface.apply_last_report`).
Not of a canceled voucher: it says nothing of where the goods are.

#### B's own reports

| # | B | What moves the order |
|---|---|---|
| 18 | a parcel of the store's other carrier, with a shipment of its own | its own reports, by the same rule (rows 15 to 17), whatever A did before |
| 19 | any other number, written by hand | staff: no courier reports on it, nor on its cash, which they record once the order is delivered ([another courier's cash](other-couriers-cash.md)) |

Every numbered row is a test in
`tests/integration/shipping/test_replaced_parcel.py`, which names it. Beside it,
row 21 is `test_cash_of_another_order.py`; rows 8a and 16a, and the table of
the reports above, are `test_late_parcel.py`; the orders returned too early are
`test_repair_early_returns.py`. Rows 22 to 26 are
`tests/integration/order/test_return_receipt_tracking.py`.

`manage.py book_collected_cash` books the cash that releases before #1481
dropped: what came after the close (row 12), and BOX NOW's for an order staff
had marked as delivered (row 5). It lists them, each with its amount and what
booking it does: it pays the order, is owed back (row 12) or is a second payment
(row 13). Cash of another order (row 21) is not booked, and fails the run.
`--apply` books them. It goes order by order: the parcels of one, their numbers and
their proof are read under its locks, and the dry run judges all of them together by
the rule that books them, so it lists what `--apply` does. A parcel of the demo store
is not listed. An error leaves its order as it was, is reported at the end, and keeps no
other order or store from its turn. A refusal (row 21) is no error but the answer about
one parcel: the cash of the order's other parcel is booked all the same. The customer
paid it for this order whatever the number of the first turns out to be, its courier's
own report would book it, and holding it back would hide from the store money that it
has; once the number is settled, the next run books the rest. The customer gets no email or notification about
the order; one that it completes gives its points like any completed order, and a new
loyalty tier is told to the customer.

`manage.py reconcile_acs_order_status` replays ACS's final states through the
same rule: it lists the parcels an order no longer follows and leaves their
orders alone.
