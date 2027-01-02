# The scheduler

How the periodic tasks run and how to change, switch off or add one. Read it before you touch
`CELERY_BEAT_SCHEDULE`, write a task that beat sends, or find a job that did not run.

`celery beat` runs them with our own scheduler, `scheduler.beat.CodeOwnedScheduler`, a
`celery.beat.Scheduler` subclass. We do not use `django-celery-beat`: it caps the newest Django it
accepts, which would block a Django upgrade until it published a release.

## Where things live

| What | Where |
|---|---|
| What runs and when | `CELERY_BEAT_SCHEDULE` (`src/settings/schedule.py`, `get_celery_beat_schedule()`) |
| Whether a slot is due | Celery's `crontab` |
| On or off, last run, run count | `scheduler.PeriodicTask`, one row per entry, in the `public` schema |

- **To change when a job runs**, change the settings and deploy.
- **To remove a job**, remove its entry. Beat deletes every row the settings do not declare when it
  starts, so no migration is needed.
- `celery.backend_cleanup` is the one entry not in the settings. Celery installs it while
  `CELERY_RESULT_EXPIRES` is set.

## What beat guarantees

- **A restart loses nothing.** A run is saved as soon as it is sent. A new pod sends an overdue entry
  once, however many slots passed.
- **A restart repeats nothing**, unless the process dies between a send and its save. A task must
  tolerate that, which `CELERY_TASK_ACKS_LATE` requires anyway.
- **A failed publish is retried** every `PUBLISH_RETRY_SECONDS` and logs an error each time. So a broker
  restart does not cost a daily job its day, and one entry that cannot be sent holds up no other.
- **A database outage does not stop sending.** Beat keeps its last known switches and saves the runs when
  the database is back. At start it needs the database, and the container restarts until it has it.

**`expires` in an entry's `options` discards a late message.** It counts from the send, and the run is
already recorded. Set it only on an entry that runs again within the hour, which a test enforces: a daily
job discarded because a worker was down would lose its day.

## Run one beat

Neither Celery nor this scheduler stops two beats from sending the same tick. The Deployment has one
replica and the `Recreate` strategy, so every deploy leaves a short gap. Run one beat locally too.

## Time zones and clock changes

Times are Athens local (`CELERY_TIMEZONE`). Around a clock change Celery's crontab decides:

| Change | What happens |
|---|---|
| Autumn, 04:00 back to 03:00 | The repeated hour is skipped and nothing runs twice. A `*/5` job has a 65-minute gap, a `*/15` job 75, an hourly job 120. |
| Spring, 03:00 to 04:00 | A job in the missing hour runs once at 04:00. |

`GrooveShopBeatSilent` fires during the skipped autumn hour. The alert is correct and needs no action.
`tests/integration/scheduler/test_beat.py` replays both changes, so a Celery upgrade that changes them
fails a test.

## The admin

`Background Jobs → Periodic Tasks` on the platform console reads the schedule, switches an entry off or
on, and runs one by hand.

- Off survives a restart. Switching on sends no slot missed while off (`resumed_at`).
- A run by hand is not recorded as a run, so it does not move the next slot.
- "Did it run?" is answered by `last_run_at`.

## Asking whether a job is on

Code that promises a customer something a job will do asks `PeriodicTask.objects.is_on(name)`: the
settings declare the entry and its row is enabled. An entry a deploy removed is off at once, although its
row stays until beat restarts.

Callers: `emails.gates.ScheduleGate`, `paymentDecidedBy` ([order cancel](order/cancel.md)) and
`payment_hold.answer_overdue` ([repeats](order/creation-repeats.md)).

## The two money jobs

Both run once per store, suspended stores included, since their customers' money is at stake too.
Neither has `expires`, so the next run catches a lost one.

| Entry | Every | What it does | Read |
|---|---|---|---|
| `reconcile-pending-refunds` | Hour | Asks the payment provider what became of each overdue `PENDING` refund attempt | [Refund execution](order/refund-execution.md) |
| `allocate-credit-sources` | 5 minutes | Decides refunds and chargebacks that owe a credit document and have no allocation | [Credit VAT split](order/fiscal-credit-vat-split.md) |

## Source

| File | What it does |
|---|---|
| `src/scheduler/beat.py` | The scheduler |
| `src/scheduler/models.py` | `PeriodicTask`, `is_on`, `switch_on`, `switch_off` |
| `src/scheduler/admin.py` | The console screen and its actions |
| `src/settings/schedule.py` | `CELERY_BEAT_SCHEDULE` |
| `src/settings/celery.py` | `CELERY_BEAT_SCHEDULER` |
| `tests/integration/scheduler/` | Tick-by-tick behaviour on a clock the test owns |
