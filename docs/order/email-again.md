# Order system: staff send an email again

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here. Source:
`src/order/communications/send_again.py` (what is offered, and the press),
`src/order/communications/due.py` (what the order makes due) and
`src/order/admin/order_email_again.py` (the dialog); every row below is a test
in `tests/integration/order/email_again/`.

The order's page has "Send an email again", for whoever may change orders. It
lists the emails the order as it is now makes due, each with when it last went,
to which address and how it ended; one is chosen and goes to the order's
address as it is now, in the order's language. An account and a guest get the
same.

## What an order offers

| The order | Its emails |
|---|---|
| A card order nobody paid | none: it was never announced. Once staff change it to cash or a transfer ([§4.5](pay-way-change.md)) it is, and the next row applies |
| Placed and standing: cash on delivery, transfer, BOX NOW pay on the go, or a card that was paid | its confirmation (`order.received`, or `order.payment_confirmed` once a card payment went through) |
| Its payment went back in full | no confirmation: "waiting for payment" or "payment confirmed" would not be true |
| Shipped, with a tracking number of a voucher that stands | `order.shipped` |
| Delivered, completed, canceled, returned, closed as refunded | that status's own email |
| Completed by itself after "delivered" | `order.delivered`: the customer was not told of the completion |
| In a status it reached without a word to the customer (`suppress_status_ws_<status>`: never confirmed, or a parcel refused at the door) | none for the status |
| A receipt that `Invoice.is_deliverable` | the receipt |
| Each refund the provider did not report failed | the email of that refund |
| Each credit document registered in myDATA | the credit document |

An email the store turned off, or whose feature is off, is not offered. The
review reminder is marketing and never is.

Three emails about an order are not among them, because they are sent outside
the claim below: the carriers' "out for delivery" and "at the locker", which
are about one moment of the parcel, and the acknowledgement of a withdrawal,
which goes to the address its statement names and not to the order's.

## What it says

A mail sent again starts with a line that says so (`RenderEnv.again`, each
builder's `again`), and which part of it is as it was:

| Email | As it was | As it is now |
|---|---|---|
| Confirmation | the lines and prices, the date it was placed, the withdrawal period and the terms the order recorded | the addresses, the payment, who pays a return |
| Shipped, a status | the day of the delivery (`reached_at`: a completed order's `status_updated_at` is the completion's; none is named when the history does not know it) | everything else |
| Refund | the refund and its amount: "the same refund, not a second one" | what is left of the payment |
| Receipt, credit document | all of it: the stored PDF, with its number and MARK | — |

**A document sent again is not a new one, and its PDF carries no "copy"
mark.** Law 4308/2014 has the seller give the customer a counterpart of the
document («Αντίτυπο αυτού του εγγράφου παραδίδεται, αποστέλλεται ή τίθεται στη
διάθεση του πελάτη», art. 12(1)) and lists what the document must carry (art.
12(2)), without such a mark. The email's body says that it is the document
already issued. Nothing is sent to myDATA. A credit document's PDF is rendered
for its first email only, so every later one carries the same file.

A receipt goes as its stored PDF is now. "Regenerate receipt (same number)"
renders that PDF again with the seller's and the buyer's details of today, also
after the receipt has its MARK; the number, the issue date, the MARK and the
amounts stay. A receipt sent again after it shows those details, not the ones of
the first email.

## The press

The claim ([`email-claim.md`](email-claim.md)) stays the only gate. Under the
order's row lock, and in the transaction that queues the task, the press gives
the email's mark to a new task id; the task is the one that sends the email for
its event, told the keyed hash of the address staff saw (`emails.optout.address_hash`:
a message names no address).

| The press | What goes out |
|---|---|
| One | one, to the address the dialog showed |
| A second from the same dialog, or a second person's from a dialog opened before | nothing: the choice names the newest line of the order's history about the email, and the first press wrote one |
| While a task has the email: a retry that waits, a press no worker has taken | nothing: "already on its way out" |
| The task that had it is gone (below) | one: the press takes the email over |
| The order moved on before the task ran (canceled, its voucher canceled, the refund failed, the document canceled) | nothing, and a line in the order's history that says so |
| The order's address changed after the press | nothing: the task sends only to the address staff saw (`ADDRESS_CHANGED`). A line in the history asks for a new press |
| The store turned the email off after the press | nothing, and a line in the history |
| A retry, or a message delivered again after a worker died | the same one, under the same id |
| From a new dialog, once it was sent | one more |
| The address, or what the order makes due, changed since the dialog opened | nothing |
| No address, an erased customer, or an address on the suppression list | nothing, and what to do |

The task sends from the order as it read it under the lock when it took the
email, so what was judged is what is sent.

A send that does not go out puts the mark back as it was before the press
(`EmailMark.take_back`). An email that had gone stays sent, so no event sends it
a second time, and the page and the "Ship" dialog go on saying that the customer
was told: the press keeps that in `<mark>_sent_before` of the order's metadata, a
confirmation in `confirmation_email_sent_at`. One that had never gone is nobody's
again, and the next event that asks, or the next press, sends it.

**While a release rolls out** (minutes), a worker of the release before this one
may still run beside the new page. It cannot run a press, whose argument it does
not know; it writes no time as it retries an email, so a press can take over one
it is still sending; and it can mark as sent an email a press has taken. An email
staff send in those minutes can then stay "on its way" for 35 minutes, or go out
twice.

**A task that is gone.** The hard time limit ends a task without a word, a
deferred publish is dropped after `DEFERRED_DISPATCH_RETENTION_DAYS`. Nothing gives the
mark back then. Each try writes the time as it takes the email (`<mark>_at` in the
order's metadata, `RefundNotification.created_at`); it ends within
`CELERY_TASK_TIME_LIMIT`, and the next one starts after the task's retry delay.
A mark older than both together (35 minutes) names no try under way, unless its
publish is still kept as a `DeferredDispatch` or the database was away when it was
due (`docs/celery-results.md`): `EmailMark.is_abandoned`. The
dialog then says that there is no record that the email went out, and a press takes it over.

A copy that shows up after that all the same (one of those, a queue nobody read for hours) is
stopped by the mark. A press's task sends only while the mark holds its own id,
so it does nothing once a later press has the email, sent it or gave it back. An
event's task stands down while a later press has it or sent it; when that press
gave it back, it sends the email, which nobody had got.

In one case the mail left all the same: the mark could not be
written after the send, twice ([`email-claim.md`](email-claim.md)).

The address is judged when the dialog opens, at the press and by the pipeline
as it sends. A hard bounce puts it on the suppression list only where the
provider reports bounces (Resend); over SMTP a refused address shows as "could
not be sent".

## The record

`EmailLog` names no order, so how a send ended is a NOTE in the order's history
whose `new_value` also holds `order_email` (`EmailMark.name`), `type` and
`about` (which email), `to`, `status` and `log`, the uuid of the `EmailLog` row.
`EmailClaim` writes it for every order email under the claim, sent or not,
whoever asked, in the transaction that changes the mark: the lines are in the
order of the sends, and one written after the customer's data was erased holds
no address. An event's email that the store has turned off leaves none. A press adds a line of its own, with who asked (`by`) and no
`status`. The order's page words both in the language it is read in
(`order_email_again.history_line`), from these values; the text stored beside
them is English, like every note's. The dialog reads the last one with a
`status`, and prefers what the provider reported since on the `EmailLog` row
while that row is kept.

An email sent before these notes existed says that there is no record of when
and where to, and its note on the order's page is the English text that was
stored. `to` can be an address the order no longer has, and erasing the
customer's data looks for it, in the text of the older notes too
(`order.privacy`).
