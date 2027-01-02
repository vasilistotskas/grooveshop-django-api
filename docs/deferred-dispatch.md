# Tasks queued after a commit

How a Celery task that follows a change is published, and what happens when the broker is down or blocked.
Read it before you queue a task, write one that can run twice, or look at a `DeferredDispatch` row or a
RabbitMQ alarm.

## Queue with `dispatch_on_commit`

`tenant.celery.dispatch_on_commit(task, args=..., kwargs=...)` queues a task after the surrounding
transaction commits, with the store's schema pinned when you call it. Every task that follows a change goes
through it: an email, a live notification, an attachment scan.

- **A task queued this way can run more than once.** Make it safe to run twice
  ([below](#one-dispatch-one-task-id)).
- **Inside a hook that runs in another `on_commit` hook, pass `schema_name=`.** The connection no longer
  says which store it was. The loyalty tier receivers and `_flush` in
  `src/core/cache/invalidation.py` do this.
- **`then=`** runs after the task is published or kept, in the pinned schema. It does not run when not even
  the row could be written, so what it records never outlives a message that was neither sent nor kept.

Publishers include the order emails, the carrier voucher and shipment tasks, the myDATA chain in
`src/order/tasks/`, data export and account erasure, comment-liked notifications, search reindexing, cache
purges, the offer refresh and carrier arrival notices.

### What keeps no row

| Publish | Why |
|---|---|
| Analytics beacons (search click, recommendation event, search analytics, Meta browse events), through `tenant.celery.publish_or_drop` | Anonymous traffic would become database rows. The event is dropped and only the first failure is logged |
| A publish that is its own repair: a webhook the provider redelivers (BOX NOW, Resend), a staff click that committed nothing, a sweep or poll task that runs again, the demo reset fan-out, `redispatch_deferred_tasks` | Nothing to keep. A destructive staff action must not run days later |
| A Celery `chain` | It cannot be a row |

A task published through the helper that publishes the next link of a chain, such as
`send_invoice_to_mydata` then `send_invoice_email`, keeps its own short-circuits (the MARK check, the
reserved-email flag).

## When the broker is unreachable

The change is committed, so an error could only answer `500` for work that was done. A publish that fails
with `TRANSIENT_NETWORK_ERRORS` never reaches the caller:

1. It is logged at `ERROR`: "Publishing <task> failed after its change committed".
2. It is kept as a `tenant.DeferredDispatch` row in `public`: task, `args`, `kwargs`, headers with the
   schema, and options. If the row cannot be written either, the log line says what the work was, with
   secrets masked (`safe_task_arguments`).
3. `tenant.tasks.redispatch_deferred_tasks` (beat, every minute) publishes the rows again and deletes each
   once its task is out.

- A row that fails again waits `DEFERRED_DISPATCH_BACKOFF_SECONDS * 2**attempts`, capped by
  `DEFERRED_DISPATCH_BACKOFF_CAP_SECONDS`. While the broker is down the sweep stops after the first row.
- A row older than `DEFERRED_DISPATCH_RETENTION_DAYS` is deleted with an `ERROR` and its masked payload.
  **The work was not done**, and for a myDATA document a filing did not happen. Act on that log line.
- One failure tells the process to keep the next publishes without trying, for
  `DEFERRED_DISPATCH_BROKER_DOWN_SECONDS`. An order makes six publishes, and each would otherwise wait out
  Celery's connection retries.
- Celery raises `OperationalError` for every transport error, including a TLS failure and a nacked message,
  so those are kept too. Anything else, such as a `TypeError` from bad arguments, is a bug and raises.
- Django exports no metric for this. The number of rows is the number of publishes waiting.
- A row holds the task's arguments as they are, which can include a reset link or a login code. A database
  dump taken during an outage captures them. The logs never show them.

### One sweep at a time

A sweep holds a session-level advisory lock and publishes outside any transaction. A broker that stops
answering holds a publish for the read timeout, and a transaction held that long could be ended by
`idle_in_transaction_session_timeout`, sending every published row again.

- A sweep that finds the lock held does nothing and logs a `WARNING` with how many rows are due and the
  oldest. A healthy sweep takes seconds.
- The lock ends with the session if the worker dies. The next sweep resends at most the row that was going
  out.
- An unlock that releases nothing is an `ERROR`: the pool does not reset a returned connection, so a lock
  left held would stop every sweep until the pool retires that connection.

## When RabbitMQ blocks publishers

During a memory or disk alarm RabbitMQ stops reading a connection as soon as it publishes. It sends
`connection.blocked` on that connection alone: no publish confirm, and no reply when kombu closes it. A
connection that has not published is told nothing.

`core.broker.PublishingTransport` carries every connection the app publishes on
(`GrooveShopCelery.connection_for_write`): tasks, control commands, beat and worker events. Each confirms
every publish, and the process shares one state:

1. `connection.blocked` holds the process off the broker for `BROKER_BLOCKED_HOLD_SECONDS` (60). The
   waiting publish ends with py-amqp's `Blocked`, and kombu drops that connection without a close handshake
   and retries on a new one: once for a task (`CELERY_TASK_PUBLISH_RETRY_POLICY`), without end for events,
   heartbeats and control commands.
2. During the hold a publish is refused before it writes, with `BrokerBlocked`, which kombu does not retry.
   `dispatch_on_commit` keeps it as a row.
3. `connection.unblocked` ends the hold. It arrives only on the blocked connection, which kombu has
   dropped. So after the hold the next publish first asks again: an empty message to a routing key no queue
   can have. Blocked again, the hold restarts and the real message is not written. Confirmed, publishing
   resumes.

A question that fails for another reason, such as a connection a restarted broker reset, leaves the hold
passed, so the retry asks again. One thread asks at a time and the others are refused meanwhile.

So during an alarm a process writes one message and then one question per hold. Publishing resumes up to a
minute after the alarm clears. Beat sends a missed entry again after `PUBLISH_RETRY_SECONDS`.

- **`BROKER_BLOCKED_HOLD_SECONDS` must be a finite number above 0**, and the settings refuse anything else.
  Zero would let events and heartbeats reconnect in a loop; an endless hold refuses every publish for good.
- Each question leaves one connection the broker does not read until the alarm clears. So the hold is long,
  and publishing resumes later. It does not grow with each block, or publishing would resume minutes after a
  long alarm.
- `send_task` refuses before it takes a pooled connection, since kombu replaces a pooled connection after
  any failed publish.

### A task published by a running task waits

`self.retry()`, `.delay()` or `dispatch_on_commit` inside a task is never refused
(`core.broker.waiting_through_blocks`). `Task.retry` turns a failed publish into `Reject(requeue=False)`,
which drops an `acks_late` message, so a refusal would lose the task. The message is written once and the
publish waits for its confirm, so the task runs once after the alarm clears.

The cost: the worker child is held until then, up to `CELERY_TASK_SOFT_TIME_LIMIT`. The tasks that run
every minute and always publish (`fanout_*`, `redispatch_deferred_tasks`, builder publishes) take every
child within about a minute, so the workers stop draining queues. **An alarm caused by a backlog does not
clear by itself:** free broker memory or raise its watermark.

### A worker rides out an alarm

- **Missed heartbeats never fail a publishing connection** (`PublishingConnection`). Nothing reads it
  between publishes. A worker checks its event connection's heartbeats but reads only the socket it started
  with, so a failure there would restart the consumer and redeliver every running `acks_late` task. A dead
  broker is still found by the next publish and by the consuming connection's heartbeats.
- **A query gets no answer** (`GrooveShopControl`: `inspect` commands such as `hello`, `ping`,
  `stats`), with a `WARNING`. So a worker that starts during an alarm goes on "all alone" instead of exiting
  in Celery's `Mingle` step. It skips the sync of revoked ids and clocks; nothing here revokes tasks.
- **Every other control command still raises** (`revoke`, `shutdown`, `pool_restart`, `rate_limit`), so an
  operator sees it was not delivered.

### Timeouts

- `BROKER_PUBLISH_READ_TIMEOUT` (5 s) bounds a reply the broker never sends, such as the confirm of a
  connection it blocked without saying so. A healthy broker answers in under 50 ms at half a CPU.
- Every synchronous reply on a publishing connection must arrive within it: a confirm, a declare, a channel
  open. A timeout is recorded as `OperationalError: timed out`.
- Writes need no option of their own: py-amqp's default `TCP_USER_TIMEOUT` ends a blocked write.
- The read timeout applies on Linux only, where every deployment runs. Windows would read the value as
  milliseconds, so a Windows host has no read bound.
- A worker's consuming connection keeps kombu's own transport. A read timeout there drops the connection and
  RabbitMQ redelivers every running task.

Tests: `tests/unit/core/test_broker_blocked.py` (a fake broker that blocks) and
`tests/unit/core/test_celery_publishing_connections.py` (a peer that never answers).

## When a worker loses its consuming connection

The worker cancels its running `acks_late` tasks
(`CELERY_WORKER_CANCEL_LONG_RUNNING_TASKS_ON_CONNECTION_LOSS`), and the broker redelivers each once.
Without it a task would finish, fail to ack and run twice. Worker pods keep Kubernetes' 30 s grace period,
and a task still running after it is killed and redelivered. **Every task must tolerate redelivery.**

## Work a task takes from Redis or a flag

Work must stay recoverable until it is done.

**Redis sets.** The batched cache purge, the offer reindex and the builder page purge hand work over in a
set. `CustomCache.claim_set` moves it to an in-flight set, and the task calls `settle_claim` when done. A
cancelled, killed or failed task leaves it, and the next claim takes it over. An edit made during the work
lands in the pending set.

**Cache purges that could not be done:**

- What a later purge can do (backend unreachable or silent, `408`, `429`, `5xx`) goes back into the set, for
  that backend alone (`products:gateway`). No task repeats itself.
- `fanout_queue_owed_cache_purges` (beat, every minute) queues the purge of every store whose set holds
  anything. It also picks up what a dead worker or a lost message left.
- An edit committed while Redis is away goes in the message of `core.tasks.add_purge_names_task`, which
  tries for a little over ten minutes. Its failure is one `ERROR`.
- One purge per store runs at a time (`held_if_free`). Another task leaves the set to the sweep.
- A backend that has failed a store for over two minutes is one `ERROR`, until a run leaves nothing for it.
- What no later purge can do (another `4xx`, a store with no primary domain) is an `ERROR` at once and is
  dropped. An unconfigured backend owes nothing.
- The sets live `DEFERRED_WORK_SET_TTL_SECONDS`, the rows' retention plus a day, so a row republished after
  an outage still finds every write.

**Database flags.** The review-request and low-stock emails read, mail and then mark, under an advisory lock
(`core.db.locks.held_across_calls`). Never mark first: a mark set before the call loses the call with a
killed worker. A worker killed after the mail and before the mark mails again (at least once).

## One dispatch, one task id

Each call gets a task id of its own (`task_id`, unless you pass one). The failed publish's message, the
sweep's copy, a redelivery and every `retry()` keep it. So an effect keyed on it happens once.
`tenant.celery.dispatch_key(namespace, *parts)` makes that key from the task id and what tells the task's
effects apart, such as a recipient. It returns `None` outside a task. A dispatch made inside a task has an
id of its own.

| Effect | How a second copy is stopped |
|---|---|
| Email | `send_email` derives the delivery id from the task id and sends under an advisory lock on it ([delivery](emails/delivery.md)) |
| An order's email | The order or refund holds the id of the task sending it, so another task stands down ([email claim](order/email-claim.md)) |
| In-app notification | `create_user_notification` writes under a unique `Notification.dispatch_key`: a second copy gets the first row back, or nothing once the user removed it. The push claims `NotificationUser.pushed_at` first ([order notifications §6.4](order/emails-and-notifications.md)) |
| Meta Conversions API | Each event id is fixed before a re-run; `MetaCapiEventLog` is checked and the event sent under a lock on it. A copy whose wait for the lock runs out retries and finds it sent. The request is bounded by `META_CAPI_TIMEOUT_SECONDS` |
| Recommendation events | `event_key` is unique per showing, so a second copy, or a beacon sent again, inserts nothing |

A task whose effect is a state of a row needs no id, and its state also covers dispatches from different
paths:

- When the effect is the row's own state, claim it (compare-and-set, unique row).
- When the state records a call to another service, such as a mail, read, call and mark under
  `held_across_calls`.

Two examples:

- **Product alert** (`product.tasks._notify_alerts`): read, mailed and marked under a lock on the alert. A
  switched-off type leaves every alert armed.
- **Gift card delivery** (`giftcard.tasks.deliver_gift_card_email`): reads `delivered_at` and sends under a
  lock on the card. It skips a card that may not be mailed (blocked, expired, empty, no recipient, held for a
  dispute). A daily sweep queues what is due and unsent (`GiftCardQuerySet.due_for_delivery`), so a delivery
  that sent nothing (feature off, mail failed, task lost) is made again. A card staff issued without a date
  is not due: staff send it with the resend. Neither is one whose address refused it three times; staff are
  told ([email types](emails/types.md)).

## What the table cannot see

A worker killed between the commit and the publish loses the dispatch without raising. Give a task whose
work is a state of a row a sweep over that state: that sweep is its guarantee. Today:

| Task | Sweep |
|---|---|
| `contact.tasks.scan_contact_attachment` | `rescan_pending_attachments`, every 30 minutes, for attachments `PENDING` past `CONTACT_SCAN_PENDING_AFTER_MINUTES` |
| `agent.tasks.deliver_agent_order_event` | `deliver_due_agent_order_events`, every minute ([agent order events](agent-order-events.md)) |
| `core.tasks.invalidate_cache_surfaces_task` | `fanout_queue_owed_cache_purges`, every minute |

A task with no such state, such as a transactional email or a live notification, is covered only for a
publish that fails. A process killed in that instant is the one gap.
