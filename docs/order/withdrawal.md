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
| Emails | `order.withdrawal_received`, `team.withdrawal_received` (`src/order/emails.py`), sent by `src/order/tasks/withdrawal.py` |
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
the period and never shorten it.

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
  `RefundService.refund_order(..., withdrawal=)`). `refund_lines.linked_units`
  splits what each line has had back by that link: it walks the line's holding
  goods rows in the order their attempts were made, the value adding up, and
  gives each row the units its value newly covers, so the split is exact to the
  cent. A refund still PENDING counts, a declined one does not.
- **Restock**: the units put back for a statement are counted on its line
  (`OrderWithdrawalItem.restocked`, written only by
  `WithdrawalService.record_restock`). A restock made for no statement is
  `OrderItem.refunded_quantity` alone.

For a line of `n` units, `R` is the most of `refunded_quantity` and the units
its holding refunds paid for (a refund made for a statement is in it too); a
standing statement of `q` units still has `out = q - min(q, max(restocked,
paid))` of them unrefunded (`refund_lines.line_room`); `S` is the units of the
standing statements together. The line's used units are
`min(n, max(S, R + sum(out)))`: a refund made for a statement never counts
beside it, one made for none always does, and a rejected statement's links
count as plain refunds. `S` is a floor, so a statement closed by a restock
beside one closed by a refund stay two units. A goodwill refund (a bare
amount) names no units and uses none up. For one statement, money and goods
have rooms of their own: a refund made for it is checked against the units no
refund made for it has paid for (`statement_refund_room`), a restock against
`quantity - restocked` on its line (`record_restock`). The goods usually come
back first, and their restock must not use up the refund's room.

Source files: `src/order/withdrawals/service.py` (`_lines`),
`src/order/refunds/refund_lines.py` (`linked_units`, `line_room`,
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
and `accepted` to `refunded` or `rejected`. A rejected statement gives its
units back. Once the order's buyer data is erased a statement takes no
note (`WithdrawalStatusError`, checked under the order lock the erasure holds),
so a rejection cannot write the buyer's name back. No move emails the customer. Who moved it is in the admin's log
(`LogEntry`), not the order history: a staff identity's id belongs to the
platform's user table.

The moves are guarded by what was refunded for the statement, the order
locked first and the statement second:

- **`mark_refunded`** needs every unit of the statement paid for by a SETTLED
  refund made for it (`statement_refund_room(settled_only=True)` is 0 on every
  line; a line worth nothing is left out). A restock alone does not count:
  refunded means the money went back. It answers
  `WithdrawalStatusError` ("the refunds made for this statement do not cover it
  yet") otherwise, so the move is for a refund whose result arrived later (a
  webhook, the reconciliation).
- **`settle_if_refunded`** makes the same move for an ACCEPTED statement when
  that holds, and returns whether it moved; a pending refund leaves it
  ACCEPTED.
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
statement becomes REFUNDED when the settled refunds cover it. The Accept and
Mark-as-refunded dialogs point to it; "Mark as refunded" stays for a refund
whose result arrived later.

Statements are personal data: see
[`docs/gdpr-erasure.md`](../gdpr-erasure.md).
