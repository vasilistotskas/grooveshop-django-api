# Order system: which task sends an order's email

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here. Source:
`src/order/communications/email_claim.py`; every row below is a test in
`tests/integration/order/test_email_claim.py`, but the hard time limit's.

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

The order's page and the "Ship" dialog say that the shipping email went out only
once its mark says sent (`order.tasks.shipping_email.shipping_email_settled`).

| How the task ends | The mark |
|---|---|
| Sent | sent, and the history note is written by the copy that marked it |
| A failure a retry can fix | keeps the task's id until the retry |
| Out of retries; refused for good (an SMTP 5xx, an HTTP 4xx); the retry could not be queued | given back: the next task that asks sends |
| The address is suppressed, or there is none | given back |
| The store turned the email off | sent, so turning it on sends nothing about the past; the confirmation's is given back, since `confirmation_email_sent_at` is the proof that the customer was told |
| The worker is killed | keeps the task's id: the message is delivered again under the same id, and goes on |
| The hard time limit (`CELERY_TASK_TIME_LIMIT`, 30 minutes) ends it | keeps the task's id, and nothing delivers the message again: the task's failure is on record and the email is not sent |

A worker killed after the mail server took the message and before
`emails.log.mark_sent` wrote it down makes the email go out **twice** over
SMTP (Resend drops the repeat by its idempotency key). That is chosen over the
other way out, a customer who is never told. Killed after that write, the
pipeline finds the delivery sent and sends nothing.

The release before this rule marked an email `true` (a refund's row without a
task) as it took it. Such a mark counts as sent, except to a retry that release
had queued: it lacks the header `MARKS_NAME_THEIR_TASK`, the mark is its own,
and it goes on. That exception goes with the next release.
