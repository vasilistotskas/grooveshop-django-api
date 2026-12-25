# Order system: withdrawal

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 7.5 The withdrawal function

The consumer's right to withdraw from a distance contract, made as a function
on the store's site: art. 9 and 11a of Directive 2011/83/EU (art. 3ζα of
ν. 2251/1994, added by ν. 5317/2026). The storefront draws the button and the
form; this is what it calls.

A withdrawal is a **statement**, not a refund. It moves no money and no stock:
staff accept or reject it, and refund through "Refund this statement" on its
page, or "Return and refund" on the order ([§7.2](refunds.md)), once the goods
are back.

| What | Where |
|---|---|
| The rules: who, until when, which units, status moves | `src/order/withdrawals/service.py` (`WithdrawalService`, the only writer) |
| `OrderWithdrawal`, `OrderWithdrawalItem` | `src/order/models/withdrawal.py` |
| The refunds made for a statement | `RefundAttempt.withdrawal` (`src/order/models/refund_attempt.py`), `src/order/refunds/refund_lines.py` |
| API | `src/order/views/withdrawal.py`, `src/order/serializers/withdrawal.py` |
| Emails | `order.withdrawal_received`, `team.withdrawal_received` (`src/order/emails/customer.py`), sent by `src/order/tasks/withdrawal.py`; before any statement, the order confirmation states the withdrawal terms for the order's period and attaches the model withdrawal form (`src/order/confirmation_documents.py`, [§6](emails-and-notifications.md)) |
| Admin | `src/order/admin/withdrawal.py` (the statement page and "Refund this statement"), `src/order/admin/return_refund.py` (the refund and restock it shares with the order), and a read-only tab on the order |

### Until when

The order's own `withdrawal_period_days`, counted from the first time the
order reached DELIVERED; the last day counts whole, in the platform's time
zone (`TIME_ZONE`).
The period is fixed when the order is placed, as `max(14, RETURN_WINDOW_DAYS)`
read then (`Order.snapshot_placement_terms`, which also freezes how the order
is to be paid, `placed_settlement`, and is called by `Order.save` for a new row
and by the demo seeder's `bulk_create`), because it is a term of the
contract the shopper accepted and the store's legal pages state the same
setting: a store that lowers its return window later shortens no order already
placed, and one that raises it lengthens none. The column is not editable (no
form, no serializer) and a database CHECK (`order_withdrawal_days_min`)
refuses a value below 14. Orders that existed when the column was added got
the store's window of that day (`order` 0122). An order the previous release
placed while this one rolled out holds 14, the column's default. A
period whose last day is a Saturday, a Sunday or a public holiday ends with
the next working day (Regulation 1182/71 art. 3(4), applied by recital 41 of
Directive 2011/83/EU): `shipping.delivery.next_business_day`, on the Greek
public-holiday calendar the delivery dates use. A statement is judged by the
moment the customer confirmed it, which is also its `submitted_at`, not by
when the order's lock was granted. The 14
is the law's and a constant (`LEGAL_WITHDRAWAL_DAYS`): a store can lengthen
the period and never shorten it. The rule is one function,
`core.withdrawal_period.withdrawal_period_days` (`src/core/withdrawal_period.py`):
the order records its period with it, and `GET /api/v1/settings/public`
serves `withdrawalPeriodDays` with it, the period an order placed now gets,
which the storefront states at checkout before the order.

"Delivered" is the first `OrderHistory` STATUS row whose new status is
DELIVERED (`OrderHistory.objects.deliveries()`, which the review reminder reads
too). An order has no delivery column. Before that row exists the period has
not started and a statement can be sent. An order with no such row (created
already delivered, or moved to COMPLETED without passing DELIVERED) stays open.

A canceled order, one in status RETURNED (its goods are back with the store,
a parcel refused at the door included, which no delivery date would ever
close), one in status REFUNDED, one fully refunded (`payment_status`) and one
whose buyer's data was erased (`personal_data_erased_at`) have nothing to
withdraw from.

### Which units

A line is open for the units ordered, less those used up by:

- a refund of the line: restocked (`OrderItem.refunded_quantity`) or paid back
  by a refund by lines (`CreditAllocation`, `order.refunds.refund_lines`),
- a statement staff did not reject.

A refund made *for a statement* and that statement describe the same units, so
they are counted once; any other refund counts beside the statements. The
link is recorded, never inferred:

- **Money**: every share of a refund made for a statement carries it
  (`RefundAttempt.withdrawal`, set by
  `RefundService.refund_order(..., withdrawal=)`). `refund_lines.paid_units`
  counts the units each refund request asked for and still pays for, and
  splits them by that link ([§7.2](refunds.md)). A refund still PENDING
  counts, a declined one does not, and it gives back its own units only.
- **Restock**: the units put back for a statement are counted on its line
  (`OrderWithdrawalItem.restocked`, written only by
  `WithdrawalService.record_restock`). A restock made for no statement is
  `OrderItem.refunded_quantity` alone.

For a line of `n` units, `S` is the units of its standing statements together;
what was refunded or restocked for one of them is that statement's own units,
already inside `S`. The rest are units no statement owns: the restocked units
beyond those recorded on a statement, and the units refunds made for no
standing statement paid for (a rejected statement's links count here,
[§7.2](refunds.md)). A refund and a restock made for no statement can describe
the same units ("Return and refund" puts the goods back and pays the money), so
the most of the two counts. The line's used units are
`min(n, S + max(restocked elsewhere, paid elsewhere))`, and `n` for a line paid
back in full. A goodwill refund (a bare amount) names no units and uses none
up. For one statement, money and goods
have rooms of their own: a refund made for it is checked against the units no
refund made for it has paid for (`statement_refund_room`), a restock against
`quantity - restocked` on its line (`record_restock`). The goods usually come
back first, and their restock must not use up the refund's room.

Source files: `src/order/withdrawals/service.py` (`_lines`),
`src/order/refunds/refund_lines.py` (`paid_units`,
`statement_refund_room`), `src/order/models/refund_attempt.py`,
`src/order/models/withdrawal.py`.

### Who

- **Anyone with the order number and the email it was placed with**, for an
  order served as a guest's (`Order.served_as_guest`) only. Unlike tracking
  ([§1](overview.md)), it is not limited to `GUEST_ORDER_ACCESS_DAYS`: the
  withdrawal period bounds it.
- **The signed-in owner**, by the order id, for an account holder's order.
  Knowing someone's email never opens their account's orders (owner,
  2026-12-14); signing in and the order page's link are the account holder's
  way.

### API

| Request | Answer |
|---|---|
| `POST /api/v1/order/withdrawal/lookup` `{orderId, email}` | `{deadline, lines: [{item, name, quantity}]}` |
| `POST /api/v1/order/withdrawal` `{orderId, key, email?, fullName, lines: [{item, quantity}], reason?}` | `201`, the statement |
| `GET /api/v1/order/{id}/withdrawal-eligibility` (signed-in owner) | `{deadline, lines: [{item, name, quantity}]}`, as the lookup; `404` when nothing is open |
| `GET /api/v1/order/{id}/withdrawals` (signed-in owner) | the statements, newest first |

An unknown number, a wrong email, someone else's order and an order with
nothing left are one `404 withdrawal_not_available`. Lines that cannot be
withdrawn from are a `400` with a `withdrawal_*` or `quantity_not_positive`
code. `key` is a UUID the client makes once per statement: the same key
sent again (a retry, a second tap) answers with the statement it first
recorded and writes and mails nothing, so a partial withdrawal is never
recorded twice; a key used for another order is the `404`, also when both
orders send it at the same moment. A statement names
at most `WITHDRAWAL_LINES_MAX` lines. The two public posts share one throttle
budget with the order lookup (`OrderLookupThrottle`, scope `order_lookup`,
one bucket per visitor whether signed in or not), which fails closed; the owner's reads need sign-in and stay outside it. The reason is optional: the law does not allow asking for
one as a condition.

There is no feature switch: the right does not depend on the store's plan or
on `CUSTOMER_ACCOUNTS_ENABLED`.

### After a statement

Submitting writes the rows and an `OrderHistory` note under the order's row
lock, then queues two emails on commit. The acknowledgement goes to the
**order's** email in the order's language, with the statement's content and
the date and time it was sent (art. 11a(4)): it is required, no store switch
turns it off. The alert goes to the store's contact and owner addresses.

Staff move a statement `submitted` to `accepted` or `rejected` (with a note),
and `accepted` to `refunded` or `rejected`. Accepting one whose lines were
already refunded in full closes it as `refunded` in the same transaction
(`settle_if_refunded`, below). One with units left to refund stays `accepted`,
also when they are worth nothing: "Refund this statement" is where staff record
a free gift as back. An order whose lines cannot be valued
(`DiscountSnapshotMismatch`) leaves it `accepted` with a warning in the log. A rejected statement gives its
units back. Once the order's buyer data is erased a statement takes no
note (`WithdrawalStatusError`, checked under the order lock the erasure holds),
so a rejection cannot write the buyer's name back. No move emails the customer. Who moved it is in the admin's log
(`LogEntry`), not the order history: a staff identity's id belongs to the
platform's user table.

The moves are guarded by what was refunded for the statement, the order
locked first and the statement second:

- **`settle_if_refunded`** moves an ACCEPTED statement to REFUNDED once every
  unit of it is paid for by refunds made for it, in money no refund still
  PENDING can take back (`PaidUnits.settled`, `docs/order/refunds.md`), or
  settled refunds have paid back the whole line (`PaidUnits.in_full`: a line
  refunded in full without the link pays for its statements too). It is valued
  against the whole order, a line worth nothing is left out, and it returns
  whether the statement moved. A restock alone does not count: refunded means
  the money went back. The refund dialogs call it too, for a statement of lines
  worth nothing.
- **`reopen_if_unpaid`** moves a REFUNDED statement back to ACCEPTED when its
  refunds no longer pay for all of it: one was reported failed after it settled
  (Stripe's `refund.failed`, `book_refund_reversal`). Staff can then refund it
  again for the statement.
- **`recheck_statements(order_id)`** runs both over the order's statements. It
  runs whenever a refund attempt settles or is declined, whichever path answered
  it (the dialog, a provider's webhook, the reconciliation, staff): the receiver
  of `refund_attempt_settled` and `refund_attempt_declined`
  (`order.signals.handlers.settle_withdrawal_statements`) and the webhook of a
  refund that failed both call `recheck_after_commit`, which runs it in the
  store's schema once the booking is committed: a statement that cannot be
  valued never undoes it.
- **`refunded_by`** records what made a statement REFUNDED:
  `OrderWithdrawalRefundedBy.REFUNDS` when `settle_if_refunded` moved it,
  `STAFF` when `mark_refunded` did, empty before either (and again once
  reopened). Only a statement its refunds settled is reopened; staff's word
  stands even when a refund made later covers the statement too and then
  fails. A database CHECK (`order_withdrawal_refunded_by_status`) keeps the
  two together. Statements refunded before the field existed were filled as
  staff's word (`0129_withdrawal_refunded_by_backfill`).
- **`mark_refunded`** is staff recording that the customer was paid back, with
  no check of the refunds: for money that went back outside a refund made for
  the statement, such as a refund made in the provider's dashboard after the
  provider refused the app's attempt, which no code can tie to a statement.
- **`reject`** is refused once a refund that holds its money (pending or
  settled) was made for the statement or a restock was recorded on it.
- **`record_restock(order, withdrawal_id, quantities)`** (the caller holds the
  order's lock) refuses, with a `ValidationError`, a rejected statement, a line
  not on it and more units than the line has left to restock. The staff API's
  restock (`POST /api/v1/order-items/<id>/restock`) is made for no statement
  and records none.

**Refund this statement** (`OrderWithdrawalAdmin.refund_withdrawal`, second in
`actions_detail`, `src/order/admin/withdrawal.py`) is the order's "Return and
refund" ([§7.2](refunds.md)) fixed to one statement, and ends on the
statement's page. Its form, `RefundWithdrawalForm(ReturnOrderForm)`, offers only
the statement's lines, each filled in with the units its refunds have left to
pay for (`statement_refund_room`; the room of a line the order has already
refunded by other means is capped by what the order has left), fixes the
statement, and has no goodwill amount and no retry; the shipping switch is
there, off by default. The action is offered
(`has_refund_withdrawal_permission`) for an ACCEPTED statement with units left
to pay for, on an order where money can still be refunded
(`PaymentLedger.refund_open`), to a user who may change orders. It runs
`return_refund.return_and_refund`, so the refund is recorded with the
statement (`RefundAttempt.withdrawal`), the order's `LogEntry` names the
statement, a restock the staff member ticks is recorded on it, and the
statement becomes REFUNDED when the settled refunds cover it, also when a
refund's result arrives later (`refund_attempt_settled`,
`refund_attempt_declined`). The Accept and
Mark-as-refunded dialogs point to it; "Mark as refunded" stays for money paid
back outside it, such as a refund made in the provider's dashboard.

Statements are personal data: see
[`docs/gdpr-erasure.md`](../gdpr-erasure.md).

## 7.6 Withdrawing from a gift card purchase

Buying a gift card is a distance contract too (art. 3(1) of Directive
2011/83/EU; arts. 9 and 11a name no exception for vouchers), so the
withdrawal function takes it. A statement names the purchase, not the card:
`giftcard.GiftCardWithdrawal`, written by
`src/giftcard/withdrawals.py` alone. It pays nothing back: staff refund the
buyer in the payment provider's dashboard.

The buyer learns of it from the receipt (`giftcard.purchase_receipt`), the
contract's durable record (art. 8(7)): the purchase number the form asks for,
the right of withdrawal and the seller in its body
(`emails/base/_gift_card_contract_terms.{html,txt}`), and as PDFs the model
withdrawal form and the terms of use the purchase was made under
(`src/giftcard/receipt_documents.py`). It is sent even when the store has
switched gift cards off since the payment, and then says nothing of the card
reaching its recipient, whose email waits for the switch. The online form is
described by how the purchase was made: a guest gives the purchase number and
the receipt's address; a buyer who was signed in signs in and leaves the email
empty, because with it the lookup answers the 404 below. The terms are
`GiftCardPurchase.terms_version`, recorded from the `legalDocuments` the
purchase request names, the same field, checks and 409 answers as an order's
(`OrderLegalAcceptanceService.accept`). The field is required, as an order's
is. Purchases made while it was optional have no terms recorded, and their
receipt says nothing of terms.

The period is the store's own (`max(14, RETURN_WINDOW_DAYS)`, recorded on the
purchase when it is made), counted from the payment (the card's creation),
ending on the next working day as an order's does.

### What is owed

One function answers it (`owed_amount` in `src/giftcard/withdrawals.py`), for
the lookup, the answer, the acknowledgement, the store's alert, the admin page
and the closing test alike, from recorded facts:

```text
used     = what orders took from the card - what they gave back
since    = provider refunds made after the statement was sent
           + paid by staff
before   = the provider's other refunds
given    = max(staff removals net of staff additions, before) + since
owed     = max(0, value - used - given)     0 once the payment is reversed
lost     = used + paid by staff             0 until the payment is reversed
```

A staff removal and a refund made before the statement can be two records of
the same money (staff take off the card what they refunded), so the larger of
them counts, not their sum. Money paid back after the statement is paid for it,
and counts beside the removal. An expiry is not a use. The provider's refunds
are the payment's as the provider holds them now, so one that failed counts in
neither line; which side of the statement a refund is on is told by when it
was made (Stripe), or by when its notice arrived (Viva, which lists none).
"Paid by staff" is what was owed when staff marked a statement refunded.

The payment is **reversed** once its refunds reach the price or a dispute of it
is lost. `lost` is what the store cannot get back
(`GiftCardPurchase.unrecovered_amount`); staff are mailed when it rises. What
staff removed and what expired was never spent, so neither is lost.

### A dispute

Each dispute of the payment has a row (`GiftCardDispute`: its id at the
provider, open, lost or won, when, and who closed it). The purchase's
`dispute_status` sums them up: lost once one is, else open while one is, else
won. `src/giftcard/disputes.py` writes both and nothing else does. A refund can fail because the payment is
disputed (Stripe's `charge_for_pending_refund_disputed`), and paying the buyer
again would then pay twice, so:

- **While it is open** nothing is voided and what is owed stays owed, but every
  mail to the store says not to pay it: answer the dispute first. The
  purchase's cards are **on hold** (below), and no email carries their code
  (`GiftCardQuerySet.mailable`): not the delivery, the admin's resend or the
  expiry reminder. A bought card still unsent goes out with the first daily
  sweep after the dispute is won.
- **Lost:** the buyer has the money from their bank. The payment is reversed
  for good: a refund that fails later brings nothing back, and its alert says
  not to pay it again.
- **Won,** or closed without a loss: once no other dispute of the payment is
  open, the cards can pay again, and what is still owed is asked for again.

**On hold** (`GiftCard.is_on_hold`: the purchase's `dispute_status` is open, no
flag of its own) means that nothing new is taken from the card, because what is
spent from it is the store's loss if the dispute is lost:

- The quote and order creation refuse its code with `gift_card_on_hold` and a
  sentence that says why (`GiftCardService.refusal`). The whole request is
  refused, as for any card that cannot pay. A blocked or empty card, and one
  that had expired before the hold, is `gift_card_not_redeemable`, disputed or
  not: a win would not make it pay. One whose date passes during the hold is
  still on hold (`GiftCard.is_expired` judges it as of the hold's start).
- `POST /api/v1/giftcard/check` answers `isRedeemable: false` with the balance,
  that `reason` and the sentence as `detail` (both only when the card cannot
  pay). "My gift cards" says `onHold`. The card's admin page and list say so
  too.
- What was spent before the dispute stays spent. The store reads the amount in
  the dispute's email and on the purchase's admin page ("Used on orders"); if
  the dispute is lost it is `lost` above. An order being placed when the dispute
  arrives is waited for and counted: `open_dispute` writes the hold and then
  locks the cards, and order creation locks them before it reads the hold.
- An order already placed with the card stands, its payment link too. The same
  checkout sent again is refused while it names the card. Value that comes back
  from an order is on hold with the rest.
- The card does not expire meanwhile (`expire_cards` leaves it), and the end of
  the hold moves its expiry on by the time since `GiftCardPurchase.disputed_at`,
  its start: two disputes that overlap are one hold. Not when it had expired
  before, nor for a hold that a release before `giftcard 0016` began, which did
  not record the time. A stretch in which gift cards were switched off too,
  or a withdrawal statement stood that was then rejected, counts for both, in
  the card's favour.
- A card staff issued has no payment, so it is never on hold.

**What ends a hold**

- The provider's report: Stripe's `charge.dispute.closed`, or a Viva event after
  which the sale reads `MW` or `ML`. A Viva sale that reads finished or refunded
  (`F`, `R`) while we hold it as disputed is not disputed any more, so that
  counts as won; a suspected dispute (`MS`) or any other status changes
  nothing. Viva's answer is judged by when it was asked: one older than the
  dispute it would close, or than the closing it would undo, changes nothing.
- Staff, when that report never comes: "Close the dispute" on the purchase's
  admin page, for whoever may refund an order (`order.change_order`) and only
  while a dispute is open. It names one dispute, asks for the outcome and a
  reason, and has the same effects as the report. It asks the provider first
  and shows the answer:

| The provider says | Staff record a win | Staff record a loss |
|---|---|---|
| open | recorded | recorded |
| lost | refused | recorded |
| closed without a loss | recorded | refused |
| no dispute | recorded | refused |
| could not be read | recorded | recorded |

  The dispute keeps who, why and what the provider said; the admin history of
  the purchase and of its cards says it too, without the reason, which can name
  the buyer and is cleared with their data. What the provider reports later
  still counts: a loss voids the card. A win of a dispute staff recorded as lost
  leaves the card voided, and the store is told once to settle it with the
  buyer. A Viva sale that still reads as disputed does not bring back a hold
  that staff ended while it read so. Once it has read won, finished or refunded
  since, disputed again is a new round and does. A loss the provider reports over
  a win staff recorded replaces their entry on the dispute; the admin history
  keeps it.

| Events, from a new card of 50 | Card | It pays | Lost |
|---|---|---|---|
| dispute opened | 50 | nothing: on hold | 0 |
| dispute opened, dispute won | 50 | 50 | 0 |
| dispute opened, dispute lost | 0 | nothing: voided | 0 |
| spend 30, dispute opened | 20 | nothing: on hold | 0 |
| spend 30, dispute opened, dispute won | 20 | 20 | 0 |
| spend 30, dispute opened, dispute lost | 0 | nothing: voided | 30 |
| spend 50, dispute opened | 0 | nothing: empty | 0 |
| spend 30, dispute opened, order returned | 50 | nothing: on hold | 0 |
| dispute opened, statement | 50 | nothing: blocked | 0 |
| dispute opened, statement, reject | 50 | nothing: on hold | 0 |
| dispute opened, dispute won, the late notice of its opening | 50 | 50 | 0 |
| dispute A opened, B opened, B won | 50 | nothing: on hold | 0 |
| ..., A won | 50 | 50 | 0 |
| dispute A opened, B opened, B lost, A won | 0 | nothing: voided | 0 |
| dispute A opened, A won, B opened, the late notice of A's opening, B won | 50 | 50 | 0 |
| dispute opened, no report, staff record a win | 50 | 50 | 0 |
| spend 30, dispute opened, no report, staff record a loss | 0 | nothing: voided | 30 |
| ..., the provider reports a win | 0 | nothing: voided | 30 |
| dispute opened (Viva), the sale reads finished or refunded | 50 | 50 | 0 |
| dispute opened, the card's date passes | 50 | nothing: on hold | 0 |
| ..., dispute won | 50 | 50, its date moved on by the hold | 0 |

Each row below starts from a new card of 50 and follows the events in order.
"Back" is what the two columns "already refunded" hold together. The lookup
offers what is owed, or answers its one 404 when nothing is owed or a
statement stands; the acknowledgement states what was owed when the statement
was sent, the store's alert what is owed when it is sent. In "Emails", "store"
is that alert, and "on hold" says it tells the store not to pay yet; "refund
failed", "dispute", "loss" and "pay" are the payment alert
(`ops.gift_card_reversal`), with what it says about paying in brackets.

| Events | Card | Back | Owed | Lost | Statement | Lookup | Emails |
|---|---|---|---|---|---|---|---|
| none | 50 | 0 | 50 | 0 | none | 50 | none |
| spend 30 | 20 | 0 | 20 | 0 | none | 20 | none |
| spend 50 | 0 | 0 | 0 | 0 | none | 404 | none |
| statement | 50 | 0 | 50 | 0 | submitted | 404 | buyer 50, store 50 |
| spend 30, statement | 20 | 0 | 20 | 0 | submitted | 404 | buyer 20, store 20 |
| spend 30, order returned, statement | 50 | 0 | 50 | 0 | submitted | 404 | buyer 50, store 50 |
| spend 30, statement, order returned | 50 | 0 | 50 | 0 | submitted | 404 | as at the statement |
| provider refunds 10 | 50 | 10 | 40 | 0 | none | 40 | none |
| provider refunds 10, statement | 50 | 10 | 40 | 0 | submitted | 404 | buyer 40, store 40 |
| statement, provider refunds 20 | 50 | 20 | 30 | 0 | submitted | 404 | as at the statement |
| spend 30, statement, provider refunds 20 | 0 | 20 | 0 | 0 | refunded | 404 | none more |
| ..., order returned | 30 | 20 | 30 | 0 | submitted again | 404 | store 30 |
| ..., order returned, provider refunds 30 more | 0 | 50 | 0 | 0 | refunded | 404 | none more |
| spend 30, statement, staff paid by hand | 0 | 20 | 0 | 0 | refunded | 404 | none more |
| ..., order returned | 30 | 20 | 30 | 0 | submitted again | 404 | store 30 |
| ..., order returned, provider refunds 30 | 0 | 50 | 0 | 0 | refunded | 404 | none more |
| spend 30, statement, provider refunds 30, order returned | 30 | 30 | 20 | 0 | submitted again | 404 | store 20 |
| staff remove 10 | 40 | 0 | 40 | 0 | none | 40 | none |
| staff remove 10, staff put 10 back | 50 | 0 | 50 | 0 | none | 50 | none |
| provider refunds 10, staff remove 10 | 40 | 10 | 40 | 0 | none | 40 | none |
| statement, staff adjust the balance | 50 | 0 | 50 | 0 | submitted | 404 | refused |
| spend 30, statement, provider refunds 20, the refund fails | 0 | 0 | 20 | 0 | submitted again | 404 | store 20, refund failed (pay) |
| statement, provider refunds 50, the refund fails | 0 | 0 | 50 | 0 | submitted again | 404 | store 50, refund failed (pay) |
| spend 30, statement, provider refunds 10, the refund fails | 20 | 0 | 20 | 0 | submitted | 404 | refund failed (pay) |
| statement, reject | 50 | 0 | 50 | 0 | rejected | 50 | none more |
| spend 30, statement, provider refunds 5, reject | 20 | 5 | 15 | 0 | submitted | 404 | refused |
| spend 30, statement, erasure of the buyer's account | 20 | 0 | 20 | 0 | submitted | 404 | none more |
| statement, payment reversed by a dispute | 0 | 0 | 0 | 0 | refunded | 404 | none more |
| staff remove 10, statement, provider refunds 40 | 0 | 40 | 0 | 0 | refunded | 404 | buyer 40, store 40 |
| staff remove 10, statement, staff paid by hand | 0 | 40 | 0 | 0 | refunded | 404 | buyer 40, store 40 |
| staff remove 10, spend 20, statement, staff paid by hand, order returned | 20 | 20 | 20 | 0 | submitted again | 404 | buyer 20, store 20, store 20 |
| staff remove 10, provider refunds 10, statement, staff adjust the balance, provider refunds 40 | 0 | 50 | 0 | 0 | refunded | 404 | buyer 40, store 40 |
| statement, provider refunds 50, the refund fails, reject | 50 | 0 | 50 | 0 | rejected | 50 | store 50, refund failed (pay) |
| spend 30, statement, provider refunds 20, the refund fails, reject | 20 | 0 | 20 | 0 | rejected | 20 | store 20, refund failed (pay) |
| staff remove 10, provider refunds 10, statement, provider refunds 40 | 0 | 50 | 0 | 0 | refunded | 404 | buyer 40, store 40 |
| staff remove 10, statement, provider refunds 40, dispute lost | 0 | 40 | 0 | 0 | refunded | 404 | buyer 40, store 40 |
| spend 30, statement, provider refunds 20, dispute lost | 0 | 20 | 0 | 30 | refunded | 404 | buyer 20, store 20, loss 30 |
| expired, statement, provider refunds 50 | 0 | 50 | 0 | 0 | refunded | 404 | buyer 50, store 50 |
| spend 30, statement, provider refunds 50 | 0 | 50 | 0 | 30 | refunded | 404 | buyer 20, store 20, loss 30 |
| ..., order returned | 30 | 50 | 0 | 0 | refunded | 404 | none more |
| spend 30, statement, provider refunds 50, the refund fails, provider refunds 20 | 0 | 20 | 0 | 0 | refunded | 404 | buyer 20, store 20, loss 30, store 20, refund failed (pay) |
| statement, staff paid by hand, dispute lost | 0 | 50 | 0 | 50 | refunded | 404 | buyer 50, store 50, loss 50 |
| provider refunds 25, statement, provider refunds 25, the first fails, provider refunds 25, the second fails, reject | 0 | 25 | 25 | 0 | submitted | 404 | buyer 25, store 25, twice: store 25, refund failed (pay); the rejection is refused |
| provider refunds 25, staff remove 5, statement, provider refunds 20, provider refunds 5, the first fails | 0 | 25 | 20 | 0 | submitted again | 404 | buyer 25, store 25, store 20, refund failed (pay) |
| provider refunds 50, the refund fails | 0 | 0 | 0 | 0 | none | 404 | refund failed (card voided, pay) |
| spend 30, provider refunds 50, the refund fails | 0 | 0 | 0 | 0 | none | 404 | loss 30, refund failed (card voided, pay) |
| dispute opened | 50 | 0 | 50 | 0 | none | 50 | dispute |
| dispute opened, dispute won | 50 | 0 | 50 | 0 | none | 50 | dispute |
| spend 30, dispute opened, dispute lost | 0 | 0 | 0 | 30 | none | 404 | dispute, loss 30 |
| statement, dispute opened | 50 | 0 | 50 | 0 | submitted | 404 | buyer 50, store 50, dispute (do not pay) |
| statement, dispute opened, dispute won | 50 | 0 | 50 | 0 | submitted | 404 | buyer 50, store 50, dispute (do not pay), store 50 |
| dispute opened, statement | 50 | 0 | 50 | 0 | submitted | 404 | dispute, buyer 50, store 50 on hold |
| statement, provider refunds 50, dispute opened, the refund fails | 0 | 0 | 50 | 0 | submitted again | 404 | buyer 50, store 50, dispute, store 50 on hold, refund failed (do not pay) |
| ..., dispute lost | 0 | 0 | 0 | 0 | refunded | 404 | none more |
| ..., dispute won | 0 | 0 | 50 | 0 | submitted | 404 | store 50 |
| ..., staff paid by hand, dispute lost | 0 | 50 | 0 | 50 | refunded | 404 | loss 50 |
| statement, provider refunds 50, dispute opened, dispute lost, the refund fails | 0 | 0 | 0 | 0 | refunded | 404 | buyer 50, store 50, dispute, refund failed (dispute lost) |
| spend 30, provider refunds 20, dispute opened, dispute lost, the refund fails | 0 | 0 | 0 | 30 | none | 404 | dispute, loss 30, refund failed (dispute lost) |
| provider refunds 10, dispute lost, the refund fails | 0 | 0 | 0 | 0 | none | 404 | refund failed (dispute lost) |
| provider refunds 10, dispute opened, the refund fails | 50 | 0 | 50 | 0 | none | 50 | dispute, refund failed (do not pay) |
| provider refunds 50, the refund fails, dispute opened, dispute won | 0 | 0 | 0 | 0 | none | 404 | refund failed (card voided, pay), dispute (do not pay), pay 50 |
| provider refunds 50, dispute opened, the refund fails, dispute won | 0 | 0 | 0 | 0 | none | 404 | dispute, refund failed (do not pay), pay 50 |

### The other cases

| Case | What happens |
|---|---|
| Part held by an unpaid order | The held part counts as used. If the order is canceled, the value returns to the blocked card and is owed too. |
| Expired and emptied by the sweep, never used | Still owed. |
| Two statements at once | The purchase row is locked: one is recorded. The same `key` answers with it, any other key gets the 404. |
| A card spent between the statement and the refund | Cannot happen: the card is disabled under its row lock, which order creation takes before it reads the card. |
| A recipient who paid with the card returns the goods | The value returns to the blocked card and is owed to the buyer, whose contract was withdrawn; the recipient is not told. The statement's admin page says so. |
| Guest purchase | The purchase number and the buyer's email. |
| Purchase made signed in | The signed-in buyer alone, by the number. The number and email of such a purchase answer the 404. |
| Another person's number, a wrong email, an unknown number, an unpaid or failed purchase, a period that is over | One `404 withdrawal_not_available`. |
| A platform staff account | Never the buyer. |
| Staff re-enable the card or adjust its balance while a statement stands | Refused. |
| Staff reject a statement | The card is as it was (what a closing had taken off it is written back), its expiry moved on by the time it was blocked. Refused while money paid back since the statement stands. The note is optional once the buyer's data is erased. |
| A full refund fails and no statement stands | The purchase stays cancelled and its card voided; the store's alert says the buyer must be paid. |
| Staff pay the buyer by hand after such a failure, and a dispute is then won | Nothing records that payment, because only a statement can be marked refunded, so the store's alert asks for the money again "unless you have already paid them". |
| A refund made before the statement succeeds after it (Stripe's `requires_action`) | It counts as made before the statement. The statement closes if nothing is owed any more. |
| Two disputes of one payment | Each is followed on its own. The card pays again when none is open; a loss of either is final, and a win of the other then changes nothing. |
| A dispute's notices arrive out of order | A dispute that has closed is not opened again by its late first notice (Stripe). Viva numbers a payment's disputes alike and is read for how the payment stands now, so there a new round after a win opens again. |
| Gift cards switched off in the store | Still available: the right does not depend on the switch. `GET /settings/public` answers `withdrawalTakesGiftCards`, true while cards are on or the store has a paid gift card purchase, so the storefront keeps asking. |
| The buyer's data is erased | The statement loses the name, email and reason; what is owed stays visible. |

**Once, after the rollout that applies `giftcard 0017`.** That migration gives
each recorded dispute its row. A pod of the release before it can still open one
between the migration and its own exit, which leaves the purchase open with no
row: the provider's report still closes it, but staff have none to close. It can
also close one, which leaves the row open: the card then stays on hold after the
next dispute is won. List both in `manage.py shell` once the old pods are gone;
it reads only:

```python
from django_tenants.utils import schema_context
from giftcard.models import GiftCardPurchase
from tenant.models import Tenant

for store in Tenant.objects.stores():
    with schema_context(store.schema_name):
        purchases = GiftCardPurchase.objects.order_by("pk")
        for purchase in purchases.filter(dispute_status="OPEN").exclude(
            disputes__status="OPEN"
        ):
            print("no row", store.schema_name, purchase.pk)
        for purchase in (
            purchases.filter(disputes__status="OPEN")
            .exclude(dispute_status="OPEN")
            .distinct()
        ):
            print("row left open", store.schema_name, purchase.pk)
```

Look each one up at the payment provider. "no row": create its `GiftCardDispute`
(`dispute_id`, for Viva the purchase's `provider_transaction_id`;
`status="OPEN"`). "row left open": staff close it with "Close the dispute",
unless the provider shows it open, which is right for a purchase that lost
another dispute.

**Once, after the rollout that applies `giftcard 0014`.** That migration marks
the purchases a dispute had cancelled as lost. A pod of the release before it
can still cancel one between the migration and its own exit, and leaves its
`dispute_status` empty: a refund of it that fails later is then announced as
money to pay. List them in `manage.py shell` once the old pods are gone; it
reads only:

```python
from django.db.models import F
from django_tenants.utils import schema_context
from giftcard.models import GiftCardPurchase
from tenant.models import Tenant

for store in Tenant.objects.stores():
    with schema_context(store.schema_name):
        for purchase in GiftCardPurchase.objects.filter(
            status="CANCELED",
            dispute_status="",
            refunded_amount__lt=F("amount"),
            gift_cards__isnull=False,
        ).distinct():
            print(store.schema_name, purchase.pk, purchase.provider_code)
```

A full refund that failed leaves the same row, so look each one up in the
payment provider's dashboard and set `dispute_status` to `LOST` only where the
dispute was lost.

| Request | Answer |
|---|---|
| `POST /api/v1/giftcard/withdrawal/lookup` `{purchaseId, email?}` | `{deadline, amount, refundAmount, currency}` |
| `POST /api/v1/giftcard/withdrawal` `{purchaseId, key, email?, fullName, reason?}` | `201`, `{id, purchaseId, fullName, email, reason, status, statusDisplay, submittedAt, refundAmount, currency}` |

`email` is left out by the purchase's signed-in buyer alone. `purchaseId` is the
purchase number. Both posts share the order lookup's throttle budget
(`OrderLookupThrottle`), and `key` works as for an order.

The statement is `SUBMITTED` until it closes: `REFUNDED` or `REJECTED`. Nothing
returns to the store, so there is no accept step. Submitting queues
`giftcard.withdrawal_received` to the buyer (required) and
`team.giftcard_withdrawal_received` to the store, which is sent again when a
closed statement opens, and when a dispute is won with a statement still to pay.
A refund that fails also sends the payment alert (`ops.gift_card_reversal`). Staff work from Gift Cards, "Gift card withdrawals"
(`src/giftcard/admin.py`, `GiftCardWithdrawalAdmin`): reject with a note, or record a refund made
outside the provider. A refund made in the provider's dashboard reaches the
statement through `GiftCardWithdrawalService.recheck`, which the Stripe and
Viva refund and reversal handlers call. Value returning to the card queues the
same recheck (`giftcard.tasks.recheck_gift_card_withdrawal`).
