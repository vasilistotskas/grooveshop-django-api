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

The period is the store's own (`max(14, RETURN_WINDOW_DAYS)`, recorded on the
purchase when it is made), counted from the payment (the card's creation),
ending on the next working day as an order's does.

**What is owed** is the value of the purchase not used, less what the provider
has refunded: `price - used - refunded`. Used is what orders took from the
card less what they gave back, plus any amount staff removed from it. An
expiry is not a use. It is read from the ledger each time, never stored as a
promise.

| Case | What happens |
|---|---|
| Unspent, in the period | Recorded. The card is blocked. The whole price is owed. |
| Partly spent | Recorded and blocked. The rest is owed. |
| Spent entirely | Not available: there is nothing to pay back. A card an unpaid order holds whole counts as spent until that order is canceled. |
| Part held by an unpaid order | The held part counts as used. If the order is canceled, the value returns to the blocked card and is owed too. |
| Expired and emptied by the sweep, never used | Still owed. |
| Payment already refunded or reversed in full | Not available. |
| Refunded in part before the statement | The rest of the unused value is owed; nothing left means not available. |
| Two statements at once | The purchase row is locked: one is recorded. The same `key` answers with it, any other key gets the 404. |
| A card spent between the statement and the refund | Cannot happen: the card is disabled under its row lock, which order creation takes before it reads the card. |
| An order paid with the card is refunded later | The value returns to the blocked card and is owed. A statement already closed is opened again and the store is told. |
| Guest purchase | The purchase number and the buyer's email. |
| Purchase made signed in | The signed-in buyer alone, by the number. The number and email of such a purchase answer the 404. |
| Another person's number, a wrong email, an unknown number, an unpaid or failed purchase, a period that is over | One `404 withdrawal_not_available`. |
| A platform staff account | Never the buyer. |
| Staff re-enable the card while a statement is open | Refused: the status is read-only. |
| Refunds reach what is owed, or the payment is reversed | The statement closes as refunded and the card is emptied. |
| Staff mark it refunded (money paid another way) | Closed as staff's word; the card is emptied. |
| Staff reject it | The card is as it was, its expiry moved on by the time it was blocked. Refused once money was refunded since the statement. |
| Gift cards switched off in the store | Still available: the right does not depend on the switch. |
| The buyer's data is erased | The statement loses the name, email and reason; what is owed stays visible. |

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
closed statement opens. Staff work from Gift Cards, "Gift card withdrawals"
(`src/giftcard/admin.py`, `GiftCardWithdrawalAdmin`): reject with a note, or record a refund made
outside the provider. A refund made in the provider's dashboard reaches the
statement through `GiftCardWithdrawalService.recheck`, which the Stripe and
Viva refund and reversal handlers call.
