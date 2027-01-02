# Order system: staff change how an order is paid

> Part of [Order / Payment / Shipping / Notification System](index.md), which maps every topic to its file
> and says which file holds each § number used here.

Source: `src/order/lifecycle/pay_way_change.py` (the step),
`src/order/admin/change_pay_way_form.py` and `OrderAdmin.change_pay_way` (the
dialog). Tests: `tests/integration/order/pay_way_change/`,
`tests/integration/shipping/test_voucher_follows_the_pay_way.py` and
`test_no_cash_on_a_paid_order.py` beside it.

A card is declined, or a customer asks for it, and staff send the order for
cash, or the other way round. **"Change payment method"** on the order's page is
the one way to do it: `change_pay_way(order_id, pay_way_id, by=...)`.

**The change leaves the order as one that was placed with the new pay way, and
nobody can pay it the old way any more.** Until #1565 the admin's form wrote the
field and no more: the payment page the customer had open still worked, the
voucher asked for the whole sum at the door all the same, and the order was
never announced (#1566).

## The step

1. **With nothing locked**, the payment the order has open is ended at the
   provider of its OLD pay way, by the code a changed checkout ends one with
   (`supersede.end_payments`, [§3.2](creation-repeats.md), *Ending a payment*;
   20 seconds for all its calls). One the provider took is settled as its
   webhook would (`order.payments.settlement`), and the change is refused.
2. **Under the locks of the cart, the order and its shipments**, in that order,
   everything is judged again and written only if the order still records what
   step 1 read (`OpenPayment`, which holds the pay way too).
3. **In the same transaction** an order that waits for nothing online is
   confirmed (`OrderLifecycleService.confirm`, once per order) and its voucher is
   asked for.

What the order costs is a record and stays: no pay way's fee is added or taken
off. The dialog says so.

## When it can change

| The order | Answer |
|---|---|
| paid, in full or with a part given back | refused: its payment is recorded |
| its payment went back in full | refused: nothing is due, and nothing is sent ([below](#an-order-whose-payment-went-back)) |
| canceled, returned | refused: closed |
| a charge of another amount waits for review, or is held | refused, for good: staff keep the order and settle the difference, or give the money back, cancel it and ask the customer to order again |
| unpaid otherwise | the pay ways below are offered |

| The new pay way | Offered |
|---|---|
| any | when the order's courier can perform it (`supported_settlements`): no cash at a BOX NOW locker, no payment at a locker for ACS. One switched off at checkout is offered too, and marked: staff agree on a transfer that shoppers are not shown |
| online | when no voucher was made or asked for, and the customer could open a payment page: the order is PENDING, its payment window still fits one (an hour from its creation by default, and 31 minutes for Stripe), the store holds the provider's credentials. Later, the next sweep would cancel the order before the customer heard of it. A voucher takes the order on to PROCESSING, where nobody can pay it online and the sweep does not look |
| one that collects on delivery where the old one does not, or the reverse | not once a voucher was made or asked for (`has_live_voucher`): the parcel carries the old sum. Staff cancel the voucher first |

## The old payment

| At its provider | The change | What becomes of it |
|---|---|---|
| never opened | made | nobody is asked |
| a page that works, its card declined or not | made | ended, and read back |
| being paid, or its end not confirmed | refused, try again in minutes | as it was |
| a bank debit that takes days | refused | noted on the order (`record_payment_submitted`) |
| the same, and its pay way was deleted or the store's credentials were taken out | refused while that is so, and the button says why: nobody can be asked how it ended. Staff look in the provider's dashboard, and cancel the order when nothing was paid | as it was: a payment that lands is settled |
| paid, its webhook late or lost | refused | settled: the order is paid, confirmed and shipped |
| paid another amount | refused | booked and flagged for review |
| no answer, or none in time | refused, try again in minutes | as it was |
| the store's credentials were taken out | refused until the hold and the grace are over, then made | it ends by its own expiry |
| its pay way was deleted, or taken off without this step | the same, when a hold runs | the same |
| paid, or another page opened, between the answer and the save | refused | its webhook settles it, or the next try ends it |

A request for a payment page that began before the save records nothing
(`PaymentStartService.open_hosted_checkout`): its session is ended and the buyer
gets 409 `order_changed_during_payment`.

**A late event of the old payment** changes nothing of the new one, also when
both are of one provider. The order keeps every reference, so that a payment
that lands all the same finds it, and the change writes which of them are over:
`metadata.retired_payments` holds the Stripe session and intent and every Viva
order code the order had (`order.payments.retired_payments`). A card that Viva
reports as refused on a retired code does not fail the order, and a retired
Stripe session that completes late submits no debit. Viva's code is the one it
names for the transaction, never the one in the event. A refusal or an expiry
that Stripe reports leaves its line on the history and no more. An order whose pay way was deleted
was not changed by anybody: its card still fails.

Viva does not document what its cancel does while a bank still decides. A
payment that lands all the same is settled on the order, whatever its pay way
is: a voucher not made yet then asks for no cash, and the cash of one already
made raises the overcharge alert ([§7.3](payment-ledger.md)).

## What the order has then

| | paid later (cash, at the locker, transfer) | online |
|---|---|---|
| `payment_status` | PENDING: nothing was tried with the new pay way | PENDING |
| `payment_id` | `Order.offline_payment_id` | none |
| `payment_hold_expires_at` | none | `payment_hold.deadline`: staff tell the customer until when they can pay |
| announced | now, if it never was: the customer's and the team's email and the in-app note | when it is paid |
| cart | the order's lines leave it, if it was not announced before | kept |
| `metadata.retired_payments` | the references of every payment opened before | the same |
| voucher | asked for, if the order waited for an online payment or was not announced | refused until it is paid |
| sweep ([§7.1.1](cancel.md)) | never cancels it | cancels it unpaid, once the new time to pay is over: a run that read the order before the change looks again under the order's lock |

The note on the order's history says who changed it, from what to what. An
order announced before is not announced again, and no email tells its customer
of the change: the dialog says so.

**The voucher.** What a courier collects was fixed at checkout. The change
writes it again on a shipment with no live voucher
(`ShippingCarrierInterface.follow_pay_way`): the COD product of ACS, the
`paymentMode` of BOX NOW, and the sum to nothing, because it is written as the
voucher is requested. An order that staff moved to another courier keeps the
shipment of the first, and can be moved back to it, so that one follows too. Only
cash leaves a BOX NOW shipment as it is, because no locker takes it. A voucher of
either courier keeps the pay way.

## An order whose payment went back

An order changed to cash can be paid online all the same (the last row above),
and staff can give that money back before its voucher is made. Nothing is due
for it then, so its parcel would leave for nothing: **an order whose payment
went back whole ships nothing, whatever its pay way** (`Order.ships_nothing`,
`order.managers.order.ships_nothing_q`).

| The order | Before it left | After it left |
|---|---|---|
| for cash or at the locker, paid online and refunded | no voucher, no step, and its page says why | as it is |
| a transfer, confirmed and refunded | the same; until now it was sent for nothing | as it is |
| paid whole by gift cards or points that went back | the same | as it is |
| online, refunded | the same, as before | as it is |
| any of these, with a voucher made before (a change to cash asks for one at once) | no step, and its page asks staff to cancel the voucher: nothing cancels it by itself | the courier collects the cash the voucher names, if any. It is booked as a second payment, and the payment stays REFUNDED ([§7.3](payment-ledger.md)) |
| cash that a courier collected, refunded | only when the cash of another of its parcels came first: no voucher, no step | its receipt is still issued (`receipt_issuable` asks the status first), the parcel still arrives, and no second voucher is made for it |
| the same, and another parcel goes in the place of the first ([§5.6](replaced-parcel.md)) | – | no voucher of ours is made; one that staff write by hand stands |
| for cash, closed unpaid: its parcel came back | – | payment CANCELED, which says nothing here; no voucher is made because the order left (`may_request`) |
| closed unpaid, its goods kept and paid ([§7.4](kept-goods.md)) | – | as it is: nothing is sent for it |
| paid in part by gift card or points, the rest online, and only that rest went back | sent, and the courier asks for nothing: a known limit. The ledger of an order that had one article refunded looks the same, because a refund pays the provider's money back first ([§7.2](refunds.md)): what the gift card paid for still leaves | as it is |
| only its gift card's part went back, the cash never collected | sent, and the courier asks for what is due: the payment is still PENDING | as it is |

Who reads it: both couriers' requests (`ShipmentNotNeededError`) and their
buttons, a BOX NOW parcel created meanwhile or of unknown outcome (canceled
there), an ACS request of unknown outcome (closed, not repeated), the held
requests, the receipt with movement before the pickup, and the steps of the
order's page, its list and an AI app (`why_not_sent`).

## Who else could change it

Nobody: the field is read-only on the admin's form, in no list action, in no
write serializer (`OrderWriteSerializer.read_only_fields`) and in no action of an
AI app, and no command or task writes it on a placed order. Deleting a pay way
empties it on its orders (`SET_NULL`): such an order counts as one paid offline,
what its customer still pays is settled, and its voucher asks for no cash.
