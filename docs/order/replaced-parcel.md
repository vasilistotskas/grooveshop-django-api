# Order system: an order whose parcel was replaced

> Part of [Order / Payment / Shipping / Notification System](index.md), which maps every topic to its file
> and says which file holds each § number used here.

## 5.6 What the parcel an order no longer follows does to it

A voucher its courier would not cancel any more (on ACS's pickup list, a BOX
NOW parcel on its way or lost) can be replaced: staff write the number of
another parcel on the order ([§5](shipping.md)). The courier goes on reporting
on the first one. Below, **A** is the parcel of the shipment and **B** the
number the order follows instead.

**The rule** (`shipping.parcel_reports`, the one path of both couriers): a
report on a parcel moves its order only while the order follows that parcel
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

### A's reports, while the order follows B

The payment column is the payment status after the report. "As it was" is
PENDING for cash on delivery and COMPLETED for an order paid online.

| # | A | Courier | Order was | Order becomes | Payment | Staff note | Customer hears |
|---|---|---|---|---|---|---|---|
| 1 | on its way, at the locker, out for delivery | both | PROCESSING, SHIPPED | as it was | as it was | none | nothing |
| 2 | delivered, paid online | both | SHIPPED, DELIVERED, COMPLETED | as it was | COMPLETED | delivered | nothing |
| 3 | delivered, cash on delivery | ACS | SHIPPED, DELIVERED | as it was | PENDING until the payout | delivered | nothing |
| 4 | delivered, cash on delivery | BOX NOW | SHIPPED | SHIPPED | COMPLETED | delivered; cash | nothing |
| 5 | delivered, cash on delivery | BOX NOW | DELIVERED | COMPLETED | COMPLETED | delivered; cash | nothing |
| 6 | its cash paid out | ACS | SHIPPED | SHIPPED | COMPLETED | cash | nothing |
| 7 | its cash paid out | ACS | DELIVERED | COMPLETED | COMPLETED | cash | nothing |
| 8 | on its way back or lost; at BOX NOW also expired or missing | both | SHIPPED, DELIVERED, COMPLETED | as it was | as it was | not delivered | nothing |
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

### A's cash, whatever the order follows

| # | The order when the courier's proof arrives | Payment | Ledger | Staff |
|---|---|---|---|---|
| 11 | payment PENDING | COMPLETED | a row | the note above, only when it follows B |
| 12 | closed unpaid (RETURNED or CANCELED, payment CANCELED) | CANCELED | a row | a note, `ops.payment_after_cancel` and the "Closed orders to refund" list until it has gone back |
| 13 | paid in cash already, by another parcel | as it was | a second row | the overcharge alert ([§7.3](payment-ledger.md)) |
| 14 | this very collection is recorded already, or the order is paid with no collection on its ledger | as it was | nothing new | nothing |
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
- **Row 14** is told by the number: a collection is recorded under its parcel's.
  The orders whose cash came before the ledger have theirs under it too, since
  `order` migration `0145` ([§7.3](payment-ledger.md)), so ACS's payout of those
  days read again (`reconcile_acs_cod --days N`) books nothing. An order paid with
  no collection at all (recorded by hand, or paid online) is left as it is: this may
  be the very money that paid it.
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

### A and B both have a shipment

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

### The order follows A, or no number

| # | The order's number | A | Order | Payment |
|---|---|---|---|---|
| 15 | A's own, a child voucher of A's, none, or a canceled voucher's | delivered | DELIVERED (COMPLETED once paid) | as today |
| 16 | the same | on its way back, expired, missing, lost | RETURNED | PENDING becomes CANCELED |
| 17 | the same | on its way | SHIPPED, from PENDING or PROCESSING | as it was |

### A's number is written again

| # | The order's number, until now B's, becomes | A, as last reported | Order | Payment |
|---|---|---|---|---|
| 20 | A's own, a child voucher of A's, none, or a canceled voucher's | delivered, on its way back, lost, back or on its way | as rows 15 to 17 say | as rows 15 to 17 say |

A courier reports an end once, so nothing more would come to move the order.
Whoever writes the number queues `catch_up_order_with_its_parcel`, which applies
A's last report as if it came now (`ShippingCarrierInterface.apply_last_report`).
Not of a canceled voucher: it says nothing of where the goods are.

### B's own reports

| # | B | What moves the order |
|---|---|---|
| 18 | a parcel of the store's other carrier, with a shipment of its own | its own reports, by the same rule (rows 15 to 17), whatever A did before |
| 19 | any other number, written by hand | staff: no courier reports on it |

Every row is a test in `tests/integration/shipping/test_replaced_parcel.py`,
which names it; row 21 is `test_cash_of_another_order.py` beside it, and rows 22 to 26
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
