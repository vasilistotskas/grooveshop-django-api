# Order system: cash on delivery that another courier collected

> Part of [Order / Payment / Shipping / Notification System](index.md), which maps every topic to its file
> and says which file holds each § number used here.

Staff can send an order with a courier company the platform does not talk to, or
with the store's own driver, by writing the parcel's number by hand
([§5](shipping.md)). When that parcel is paid on delivery, nobody but the store
knows that the money came. Staff say so with **"Confirm payment received"** on
the order's page (`OrderAdmin.confirm_offline_payment`), the action that also
records a bank transfer ([§7.2](refunds.md)).

## When it is recorded

`OfflineSettlementService.why_not_confirmed` (`src/order/payments/offline_settlement.py`)
is the one rule, for the button, its dialog and the write under the order's lock.

| # | Order | Payment | Our own live parcel, paid on delivery | Number the order follows | What staff give | Answer |
|---|---|---|---|---|---|---|
| 1 | DELIVERED | PENDING | none | another courier's | the exact amount, the company, its payout's reference | paid and COMPLETED; a `COD_COLLECTION` row under `order-<pk>/<number>` |
| 1b | DELIVERED, COMPLETED: its card was declined and staff sent it for cash before the change was [a step of its own](pay-way-change.md) | FAILED | none | any | as row 1 | as row 1 or 1a |
| 1a | COMPLETED: staff completed it before the cash came | PENDING | none | any | as row 1 | paid, by the same row; it stays COMPLETED, and nothing of completing it happens again |
| 2 | DELIVERED | PENDING | none | none (the store's driver) | the same | as row 1, under `order-<pk>` |
| 3 | DELIVERED | PENDING | none: the voucher was canceled | the canceled voucher's | the same | as row 2 |
| 4 | DELIVERED | PENDING | yes | that parcel's, or none | any | not offered, refused: its courier reports the cash |
| 5 | DELIVERED | PENDING | yes | another's | as row 1 | as row 1; the dialog names our parcel, which may still report |
| 6 | DELIVERED | PENDING | on its way back, or back | another's | as row 1 | as row 1; nothing is named: it brings no cash |
| 7 | DELIVERED | PENDING | ours, with nothing to collect | ours | as row 1 | as row 1 |
| 8 | PENDING, PROCESSING, SHIPPED | PENDING | none | any | any | not offered, refused |
| 9 | DELIVERED, COMPLETED | COMPLETED | any | any | any | not offered, refused: a courier or staff recorded it first. The text says what to do with cash that a second company collected |
| 9a | DELIVERED, COMPLETED | REFUNDED: its payment went back | any | any | any | not offered, refused: nothing is due for it. The text says to give such cash back, or, if the customer kept the goods, to issue a receipt for it |
| 10 | RETURNED, CANCELED | CANCELED: closed unpaid | any | any | any | not offered, refused |
| 11 | DELIVERED | PENDING | none | another's | less or more than the order costs | refused, nothing written |
| 12 | DELIVERED | PENDING | none | another's | no reference, or no company | refused, nothing written |
| 13 | DELIVERED | PENDING | none | the number of another order whose cash staff recorded: one parcel for both, another company's parcel, or a number corrected since | as row 1 | as row 1; the dialog names the other order and its company first |
| 14 | DELIVERED | PENDING | none | its own | the payout reference another order has | as row 1 |
| 17 | row 5, and then our courier reports its cash | | | | | a second row, and the overcharge alert ([§7.3](payment-ledger.md)) |

Every numbered row is a test in
`tests/integration/shipping/test_cash_of_another_courier.py`, which names it.

- **The key is the order, and then its parcel's number.** Staff say of each order that
  its cash came, so another order's cash never stands in its way: two orders can go
  in one parcel, two companies can give one number, and a number can be corrected
  after its cash was recorded (row 13). A second time for one order is refused by its
  payment status (row 9). The company, the parcel's number and the payout's reference,
  which can cover many orders (row 14), are in the order's history with who confirmed;
  from there the dialog names each other order with cash under the same number, and
  the company that collected it (`cash_under_its_number`). What our own couriers report keeps
  its rule: one parcel's cash pays one order ([§5.6](replaced-parcel.md), row 21).
- **A second company's cash on an order a courier of ours has paid** is not booked:
  the order was paid once, and the customer paid twice. Staff give the second amount
  back themselves. In the other order (row 17) our courier's report is booked and
  raises the alert.
- **Staff read why.** The button's dialog, and its answer, say why an order does not
  take the step any more (`or_say`): a courier can report the
  cash while the page is open.
- **The provider is `other_courier`** (`OTHER_COURIER_PROVIDER`), never a
  carrier's own code: a carrier's code stands for that carrier's proof.
- **The rest is as after ACS's payout**: the same atomic step
  (`settle_cod_payment`) and what follows it (`follow_collection`, which
  `shipping.parcel_reports.record_collected_cash` calls too): `order_paid`, the
  step to COMPLETED with its points, and no message to the customer about the
  payment (a new loyalty tier is told, as after any completed order). The cash
  can be refunded like any other ([§7.2](refunds.md)).
- **Completing an order never asks for its payment** (row 1a): its points, its
  referral reward, its email and the agents' event come with the status, paid or
  not. So an order that staff completed unpaid has had them, and what the cash
  brings is what waits for a payment: `order_paid`, once, and one agents' event for
  the changed payment. `order_completed` is not sent again. Rows 3 to 7 and 11 to
  17 are the same for it.

## The cash a store has not got

`order.payments.cash_not_received.orders_without_their_cash` is one list for every
courier: the dashboard's "Cash on delivery not received" counts it and the order
list's `cash_on_delivery=not_received` filter shows it. An order is on it once,
when `ACS_COD_REMITTANCE_ALERT_DAYS` days have passed and either

- it is DELIVERED or COMPLETED, paid on delivery, and its payment is not settled (PENDING, or FAILED when a card was declined first)
  (the days are counted from the delivery, so completing an order does not take it
  off the list), or
- a courier that pays out later says that it delivered a parcel of it for cash and
  has not paid it out (`ShippingCarrierInterface.cash_not_paid_out_q`), whichever
  parcel the order follows and whatever its status. That is ACS; BOX NOW's proof
  of the cash is the delivery.

The nightly email `ops.unremitted_cod` is about ACS's parcels alone: it lists the
vouchers to ask ACS about.

Above the filtered list stands what to do for each courier
(`admin/order/cash_not_received.html`). A BOX NOW order is on it when staff marked it
as delivered and BOX NOW did not report the parcel so: its poll goes on asking,
and the report records the cash.
