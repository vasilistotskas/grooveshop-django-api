# Order system: which task sends an order's email

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here. Source:
`src/order/communications/email_claim.py`; every row below is a test in
`tests/integration/order/test_email_claim.py`, but the hard time limit's and
the second failure to give a mark back.

One email can be asked for by several tasks, and one task can run again: its
retries, a message the broker delivers again after a worker was killed, the
sweep's copy of a publish ([`deferred-dispatch.md`](../deferred-dispatch.md)).
The confirmation, the status, shipping and refund emails, the receipt and the
credit document share one rule. Each has a mark, in the column "Idempotency
flag" of [§6.1](emails-and-notifications.md): absent when nobody has the email,
the id of the task that is sending it, or sent (`true`; an empty
`RefundNotification.sending_task`; `confirmation_email_sent_at`). Every try of a
task takes the mark under the order's row lock, and sends only when nobody had
it or the mark already holds its own id.

Two emails wait for something: the shipping email for its tracking number, the
receipt for its PDF, and for its parcel when it was issued before the pickup.
Whether they are due is judged in the same step that takes or gives back the
mark, under the order's lock. The event that makes one due queues a task of its
own, which must never find the mark held by a task about to give it back.

An email that was given back goes out only when something asks for it again. A
new tracking number asks for the shipping email. Correcting the address asks for
nothing; staff do, with "Send an email again" on the order's page
([`email-again.md`](email-again.md)). That is a claim of its own: the mark, sent
or given back, goes to a new task's id under the order's lock, and is refused
while another task holds it. A mark below that "keeps the task's id" for good is
taken over by staff once that task can no longer be there
([The press](email-again.md#the-press)). A confirmation being sent again holds
both its task's id and `confirmation_email_sent_at`, and the id counts.

How each send ended, sent or not, is a line in the order's history
([The record](email-again.md#the-record)).

The order's page and the "Ship" dialog say that the shipping email went out only
once its mark says sent, and go on saying so while staff have it sent again
(`order.tasks.shipping_email.shipping_email_settled`).

"Given back" below is: the mark as it was before this task had it. An email that
had never gone is nobody's, and the next task that asks sends it. One that staff
asked for after it had gone goes back to sent, so no event sends it a second time.

| How the task ends | The mark |
|---|---|
| Sent | sent, with a line in the order's history, by the copy that marked it. The line is written with the mark, in one transaction. One that cannot be written is logged and the mark stands; when the connection broke, both are written on a second try |
| A failure a retry can fix | keeps the task's id until the retry |
| Out of retries; refused for good (an SMTP 5xx, an HTTP 4xx); the retry could not be queued | given back, with a line in the order's history |
| The address is suppressed, or there is none | given back, with a line in the order's history |
| The mail left, and the mark cannot be written (the order's lock is held for longer than a statement may wait, the connection broke) | written on a second try, at once. When that fails too it keeps the task's id: no other task sends the email again, the history line is missing, and the page does not say that it was sent |
| The mark cannot be given back | given back on a second try, at once. When that fails too it keeps the task's id, and the email is not sent |
| The store turned the email off | sent, so turning it on sends nothing about the past, with a line in the history only when staff had asked for it; the confirmation's is given back, since `confirmation_email_sent_at` is the proof that the customer was told |
| The worker is killed | keeps the task's id: the message is delivered again under the same id, and goes on |
| Its store could not be opened, and not on any later try (the database was away for longer than all of them, `docs/celery-results.md`) | as it was before that try: nobody's, or the task's id when an earlier try had marked it. The email is not sent, and staff can send it again |
| The hard time limit (`CELERY_TASK_TIME_LIMIT`, 30 minutes) ends it | keeps the task's id, and nothing delivers the message again: the task's failure is on record and the email is not sent |

An email that is about another document from now on starts over (`OrderMark.start_over`:
the receipt of a sale that was put back). A task still sending the one before it writes
its line in the history and leaves the mark alone, so the new document is emailed too.

A worker killed after the mail server took the message and before
`emails.log.mark_sent` wrote it down makes the email go out **twice** over
SMTP (Resend drops the repeat by its idempotency key). That is chosen over the
other way out, a customer who is never told. Killed after that write, the
pipeline finds the delivery sent and sends nothing.
