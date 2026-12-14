# Order system: withdrawal

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 7.5 The withdrawal function

The consumer's right to withdraw from a distance contract, made as a function
on the store's site: art. 9 and 11a of Directive 2011/83/EU (art. 3ζα of
ν. 2251/1994, added by ν. 5317/2026). The storefront draws the button and the
form; this is what it calls.

A withdrawal is a **statement**, not a refund. It moves no money and no stock:
staff accept or reject it, and refund through "Return and refund"
([§7.2](refunds.md)) once the goods are back.

| What | Where |
|---|---|
| The rules: who, until when, which units, status moves | `src/order/withdrawals/service.py` (`WithdrawalService`, the only writer) |
| `OrderWithdrawal`, `OrderWithdrawalItem` | `src/order/models/withdrawal.py` |
| API | `src/order/views/withdrawal.py`, `src/order/serializers/withdrawal.py` |
| Emails | `order.withdrawal_received`, `team.withdrawal_received` (`src/order/emails.py`), sent by `src/order/tasks/withdrawal.py` |
| Admin | `src/order/admin/withdrawal.py`, and a read-only tab on the order |

### Until when

`max(14, RETURN_WINDOW_DAYS)` days, counted from the first time the order
reached DELIVERED; the last day counts whole, in the store's timezone. The 14
is the law's and a constant (`LEGAL_WITHDRAWAL_DAYS`): a store can lengthen
the period and never shorten it.

"Delivered" is the first `OrderHistory` STATUS row whose new status is
DELIVERED (`OrderHistory.objects.deliveries()`, which the review reminder reads
too). An order has no delivery column. Before that row exists the period has
not started and a statement can be sent. An order with no such row (created
already delivered, or moved to COMPLETED without passing DELIVERED) stays open.

A canceled order, one in status REFUNDED and one fully refunded
(`payment_status`) have nothing to withdraw from.

### Which units

A line is open for the units ordered, less those used up by:

- a refund of the line: restocked (`OrderItem.refunded_quantity`) or paid back
  by a refund by lines (`CreditAllocation`, `order.refunds.refund_lines`),
- a statement staff did not reject.

The two describe the same unit once a statement is refunded, so they are not
added together: `OrderWithdrawalItem.refunded_before` records what had been
refunded when the statement was sent. A goodwill refund (a bare amount) names
no units and uses none up.

### Who

- **Anyone with the order number and the email it was placed with**, for a
  guest's and an account holder's order alike. Unlike tracking
  ([§1](overview.md)), it is not limited to `GUEST_ORDER_ACCESS_DAYS`: the
  withdrawal period bounds it.
- **The signed-in owner**, by the order id. An order served as a guest's
  (`Order.served_as_guest`) is opened by its number and email only.

### API

| Request | Answer |
|---|---|
| `POST /api/v1/order/withdrawal/lookup` `{orderId, email}` | `{deadline, lines: [{item, name, quantity}]}` |
| `POST /api/v1/order/withdrawal` `{orderId, email?, fullName, lines: [{item, quantity}], reason?}` | `201`, the statement |
| `GET /api/v1/order/{id}/withdrawals` (signed-in owner) | the statements, newest first |

An unknown number, a wrong email, someone else's order and an order with
nothing left are one `404 withdrawal_not_available`. Lines that cannot be
withdrawn from are a `400` with a `withdrawal_*` or `quantity_not_positive`
code. The two public posts share one throttle budget (`order_withdrawal`),
which fails closed. The reason is optional: the law does not allow asking for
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
units back. No move emails the customer. Who moved it is in the admin's log
(`LogEntry`), not the order history: a staff identity's id belongs to the
platform's user table.

Statements are personal data: see
[`docs/gdpr-erasure.md`](../gdpr-erasure.md).
