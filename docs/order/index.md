# Order / Payment / Shipping / Notification System

**Reference for anyone (Claude included) maintaining this surface.**
Keep these files synchronised when invariants change. Cross-references
are file paths + line numbers; the system has enough load-bearing
"don't undo this" pieces that drift here is expensive.

## Which file to read

This is one reference in several files, so each fits in one read. A
section keeps its number (§), and each number lives in one file: "§7.3"
is `payment-ledger.md`. Read the file for what you are changing, then
`invariants.md`.

| § | File | Read it before changing |
|---|---|---|
| 1 | [`overview.md`](overview.md) | anything here: the three axes of an order (status, payment status, settlement), the two "payment method" columns, the carrier adapter, opening an order by its number, a guest's orders joining the account that verifies the address |
| 2 | [`state-machines.md`](state-machines.md) | an order status or payment status transition, who may make it, the follow-up flag |
| 3, 3.0, 3.1 | [`creation.md`](creation.md) | checkout: the checkout quote (the one total) and the expected total, the one creation path (every pay way order first), locks and stock holds |
| 3.2 | [`creation-repeats.md`](creation-repeats.md) | a cart or an agent checkout submitted again: the order it resumes, the unpaid order it replaces (closing its payment, reusing its coupon, card and points), the one it is placed beside |
| 3.3 | [`creation-address.md`](creation-address.md) | delivery-address rules: the country's postcode and street rules, regions, pickup-point orders delivered to the point's address, what may change on a placed order (`order.edit_rules`: the voucher lock) |
| 3.4 to 3.7 | [`creation-records.md`](creation-records.md) | what an order stores when it is placed: acquisition source, VAT rate per line, legal acceptance, the line's name and SKU |
| 4 | [`payments.md`](payments.md) | Stripe or cash on delivery, and what every provider shares: per-tenant credentials, webhooks, fees, provider refunds, disputes |
| 4.3 | [`payments-viva.md`](payments-viva.md) | Viva Wallet: settlement and its checks, the webhook events (payment, refund, failure, fee), the return page, a lost webhook read back from Viva |
| 4.5 | [`pay-way-change.md`](pay-way-change.md) | staff change how a placed order is paid: when they can, what becomes of the old payment, of the voucher and of the announcement: the tables of cases |
| 5, 5.0, 5.3, 5.4 | [`shipping.md`](shipping.md) | the rules every carrier shares (the lock order included), shipping prices (`ShippingRate`), adding a carrier, operational alert emails |
| 5.1 | [`shipping-acs.md`](shipping-acs.md) | `src/shipping_acs/`: vouchers, the voucher hold, pickup lists, tracking polls, COD payouts, the concurrency cap |
| 5.2 | [`shipping-boxnow.md`](shipping-boxnow.md) | `src/shipping_boxnow/`: parcels, the webhook, the cancel rule, compartment sizes |
| 5.5 | [`shipping-zones.md`](shipping-zones.md) | where a store delivers: `ShippingZone` (a whole country or some regions), which zone prices a destination, the served regions and the refusals, the admin rules |
| 5.6 | [`replaced-parcel.md`](replaced-parcel.md) | which reports of a courier end a parcel's way and what each does to its order; an order whose number is another parcel's: what each report on the first parcel does to it, what the cash collected with it means, the table of cases |
| 6 | [`emails-and-notifications.md`](emails-and-notifications.md) | an order email or a live toast: triggers, locale, suppression, marketing unsubscribe, account emails |
| 6 | [`email-claim.md`](email-claim.md) | which task sends an order email: sent once, given back, a killed worker, a refused address |
| 6 | [`email-again.md`](email-again.md) | "Send an email again" on the order's page: which emails an order offers, what a second one says, the press and the claim, the record of each send in the order's history |
| 6 | [`checkout-reminder-notice.md`](checkout-reminder-notice.md) | the email that tells a guest they agreed to checkout reminders, before any of them (§6.8): when it leaves, how long the reminder waits, who gets none; the law behind the reminders |
| 7, 7.1, 7.1.0 to 7.1.2 | [`cancel.md`](cancel.md) | cancelling an order: every path, the payment hold and its sweep, asking the courier first (a customer) or after the commit (staff) |
| 7.2, first half | [`refunds.md`](refunds.md) | what a refund returns: the paths, value-based refunds, refund by lines, restock, cash on delivery |
| 7.2, second half | [`refund-execution.md`](refund-execution.md) | how `refund_order` runs: the plan from the ledger, attempts and idempotency keys, reconciliation, provider statuses, the `order_refunded` contract |
| 7.2, another courier | [`other-couriers-cash.md`](other-couriers-cash.md) | cash on delivery that a courier company we do not talk to collected: when staff record it, under which key, the table of cases, and the one list of cash the store has not got |
| 7.3 | [`payment-ledger.md`](payment-ledger.md) | `PaymentTransaction` and `PaymentLedger`: recording money, what is refundable, `amount_due`, an order paid twice |
| 7.4 | [`fiscal-mydata.md`](fiscal-mydata.md) | myDATA: the receipt at shipment, credit documents, who may issue, the settings |
| 7.4, movement | [`fiscal-movement-receipts.md`](fiscal-movement-receipts.md) | a courier or locker sale's receipt: issued when the carrier holds the parcel, its movement block, an unanswered send, an order canceled before the pickup (canceled in myDATA, credited, or held for staff) |
| 7.4, parcels back | [`fiscal-return-receipts.md`](fiscal-return-receipts.md) | a receipt's parcel that comes back undelivered: the return receipt (10.2), which returns owe one, closing the movement in myDATA |
| 7.4, a canceled receipt | [`fiscal-receipt-canceled.md`](fiscal-receipt-canceled.md) | canceling a receipt that has a credit or a return receipt, what is canceled first, and the receipt staff issue in its place: both tables of cases and the law's words |
| 7.4, VAT split | [`fiscal-credit-vat-split.md`](fiscal-credit-vat-split.md) | how a credit document is split over VAT rates (`CreditAllocation`), decided and undecided claims |
| 7.4, kept goods | [`kept-goods.md`](kept-goods.md) | an order that closed unpaid, or whose payment had all gone back, while its customer kept the goods and paid in cash: the new receipt, the turnover, the order's way back, the table of cases and the law's words |
| 7.5 | [`withdrawal.md`](withdrawal.md) | the EU withdrawal function: who may withdraw, until when, which units, the statement's API, emails and admin |
| 8 | [`invariants.md`](invariants.md) | anything: the rules that must not be undone, each with where it is explained |
| 9 | [`playbook.md`](playbook.md) | step lists: a new order email, a new status, a new API field, after a manual fix in production, a wrong email subject |

Keep each file well under 40,000 characters and its lines short: wrap
prose, and put a paragraph under its table, never in a cell. A file that
outgrows the limit is split on a subject, and this table gains a row.

Last refresh: 2027-01-02 (one step changes how a placed order is paid,
[§4.5](pay-way-change.md); a refund of a payment that never paid its order
returns no goods, [§7.3](payment-ledger.md); cash collected after everything
paid had gone back puts the sale back too, [§7.4](kept-goods.md)). Before that,
2026-12-28 (staff record the cash another courier company
collected, [its file](other-couriers-cash.md); a receipt is not canceled in myDATA while a credit of it is in
force, and staff issue another after it, [§7.4](fiscal-receipt-canceled.md)). Before that,
2026-12-27 (an order goes by the parcel it follows, and only a
report that ends the parcel's way returns it, [§5.6](replaced-parcel.md)). Before that, 2026-12-26 (staff send an order's
email again, [§6](email-again.md)). Before that, 2026-12-22 (a changed checkout replaces its cart's unpaid
order, [§3.2](creation-repeats.md); a parcel that comes back undelivered gets a return
receipt in myDATA, [§7.4](fiscal-return-receipts.md)). Before that,
2026-12-18 (a placed order's delivery address is locked once it has a live
courier voucher, and the admin answers to the same edit rules as the API,
[§3.3](creation-address.md)).
Before that, 2026-12-15 (a refund records the withdrawal statement it pays, [§7.5](withdrawal.md)). Before that, 2026-12-02 (a shopper opens an order by its number and the
email it was placed with, or a signed-in shopper's cart token,
[§1](overview.md)). Before that, 2026-11-29 (`expectedCartDigest` is required on order
creation, [§3.0](creation.md)). Before that, 2026-11-28 (settlement helpers take the locked cart as a
required argument, and a login merge moves a guest's orders awaiting payment
to the merged cart, [§3.2](creation-repeats.md)). Before that, 2026-11-24 (shipping zones: a rate belongs to a zone, a
whole country or some of its regions, a home delivery is priced by its
region's zone, an order or a saved address no home delivery reaches is
refused, [§5.5](shipping-zones.md) / [§3.3](creation-address.md); every
pay way creates the order first and pays it afterwards, [§3.1](creation.md);
before
that 2026-11-21: an order's address line 2, [§3.3](creation-address.md);
an order has one payable payment link: a request for one returns the live
one, [§4](payments.md); the cart digest leaves out the pay way and
is returned once a delivery is chosen, [§3.0](creation.md); the quote's `cartDigest`: an order created
with `expectedCartDigest` is made of what was quoted, [§3.0](creation.md);
`expectedTotal` is required on order creation, [§3.0](creation.md);
order creation takes one street line and splits its number,
[§3.3](creation-address.md); a pickup-point order is delivered to the point's
address and needs none of the buyer's, [§3.3](creation-address.md); before that
2026-11-18: an agent checkout places one order, and a repeat
of its creation is answered with that order, [§3.2](creation-repeats.md); one
checkout total: `OrderQuoteService.quote`
behind `POST /cart/quote` and order creation, and
an order created with `expectedTotal` exists only at that total,
[§3.0](creation.md); before that 2026-11-16: a staff or system cancel asks the courier after it
has committed, with no row locked, and a sweep finishes a cancel whose worker
stopped in between, [§7.1.2](cancel.md); one lock order for an order and its
shipment, the order first, [§5](shipping.md); before that 2026-11-14: an agent
order is refused while its cart's earlier
order awaits its online payment, [§3.2](creation-repeats.md); before that 2026-11-11:
a BoxNow `P410` on creation takes over the parcel
BoxNow holds under the `orderNumber`, and a cancel of a shipment with no
parcel number whose creation was sent looks it up and cancels it there,
[§5.2](shipping-boxnow.md) / [§7.1](cancel.md); before that 2026-11-10: a
BoxNow `canceled` parcel event no longer cancels
the order: it records the shipment CANCELED and an open order behind it needs
follow-up, [§2.1](state-machines.md) / [§2.3](state-machines.md) /
[§5.2](shipping-boxnow.md) / [§7.1](cancel.md); a repeat cancel of a canceled
BoxNow shipment changes nothing, [§5.2](shipping-boxnow.md); before that
2026-11-09: CANCELED is reached only through `cancel_order`:
`update_order_status` and the `update_status` endpoint refuse it, and the
`order_canceled` voucher safety net is gone, [§2.1](state-machines.md) /
[§7.1](cancel.md); before that 2026-10-29: the order emails' subject and
context are built once in `src/order/emails/` for the sender and the admin
preview, [§6.1](emails-and-notifications.md); marketing mail honours the
account-level opt-out the one-click link records,
[§6.5](emails-and-notifications.md); the store's contact/feedback notifications
and the allauth account emails, [§6.6](emails-and-notifications.md) /
[§6.7](emails-and-notifications.md); before that 2026-10-18: value-based
refunds and the negative-balance setting, [§7.2](refunds.md); refunds claim,
call and record with no transaction open across the provider, `RefundAttempt`,
Stripe `refund.failed` reversal, [§4.2.0](payments.md) /
[§7.2](refund-execution.md); before that 2026-10-13: refunding collected cash
on delivery, [§7.2](refunds.md); before that 2026-10-12: the myDATA retail
document lifecycle: a receipt at shipment, a credit document per refund, no
platform invoices, [§7.4](fiscal-mydata.md); before that the payment ledger:
partial refunds, [§7.2](refunds.md) / [§7.3](payment-ledger.md); before that
2026-09-30: every payment start refuses a non-PENDING order, a change during
the provider call wins with 409, webhook history/emails only for an applied
event, BoxNow webhook 400 for a non-object, non-UTF-8 or too-deep body; before
that: order acquisition source, admin payment-method column, then no mint
before payment, payment-after-cancel ahead of the settled guard, admin status
read-only, ACS pickup-list `blocked_unprinted`, postcode refusal). See git log
for changes since.
