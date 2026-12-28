# Migration Safety Rules

## A store's schema is migrated inside one transaction

A deploy (`migrate_schemas` in the PreSync job) commits each migration on
its own. Provisioning a store does not: `Tenant.save()`
(`auto_create_schema`) replays the whole history into the new schema
inside the caller's transaction (`tenant_create`, the platform admin's
add form), so no migration commits: an atomic one runs in a savepoint, an
`atomic = False` one straight in that transaction. Two things follow:

- A foreign key Django creates is `DEFERRABLE INITIALLY DEFERRED`, so the
  rows a data migration writes are checked at commit. PostgreSQL refuses to
  `ALTER` or `DROP` a table whose checks are still queued ("cannot ALTER
  TABLE ... because it has pending trigger events"). The migrate command
  every `migrate_schemas` run uses, `core.db.migrate_command.Command`
  (`TENANT_BASE_MIGRATE_COMMAND`), runs those checks after each migration
  when a transaction is open, as the commit would have. Without it, whether a
  data migration and a later `ALTER` of its table could share a
  transaction depended on the graph's order: v3.253.0's new leaf moved
  `shipping.0017` next to `shipping.0011` and broke every new store.
  `tests_mt/test_provisioning_in_one_transaction.py` provisions a store
  that way.
- The command settles between migrations, not inside one. Give a data
  migration a migration of its own: Django builds an added column's index
  and foreign key when the migration's schema editor closes, after a
  `RunPython` in the same migration has written rows, and rows a store's
  provisioning wrote earlier in its transaction then still have queued
  checks (`shipping` `0023`, `0024`). The migration tests drive the
  executor the same way (`tests/utils/migrations.py` settles after each
  migration through `core.db.migrate_command.settle_deferred_constraints`).
- A concurrent index build is not possible there; see below.

## Index additions on large tables

A plain `CREATE INDEX` (what `AddIndex` emits) takes a `SHARE` lock on the
table for the whole build: reads continue, every write blocks until the
index exists. On a large or live table that is an outage, so index additions
there MUST be built concurrently, which PostgreSQL only allows outside a
transaction:

- Set `atomic = False` on the migration, and give the index a migration of
  its own. Without a transaction every operation commits as it runs, so an
  `AddField` beside the build commits before it; a build that fails or is
  cancelled leaves the column applied while the migration stays unrecorded,
  and the retry's plain `ADD COLUMN` fails on it. The column goes in an
  atomic migration before it (`order` `0107_order_agent_checkout` and
  `0108_order_agent_checkout_unique`).
- Use `core.db.migration_operations.AddIndexAdaptively(model_name, index)`.
  Do not use Django's `AddIndexConcurrently`: it refuses to run inside the
  caller's transaction, and `Tenant.save()` (`auto_create_schema`) replays
  the whole migration history inside one (the platform admin's add form,
  `tests_mt`). `AddIndexAdaptively` builds `CONCURRENTLY` when no
  transaction is open (the PreSync `migrate_schemas` job) and a plain
  `CREATE INDEX` inside one (a brand-new, empty tenant schema). It also
  lifts `statement_timeout` for the build, drops an INVALID leftover first,
  and uses `IF NOT EXISTS`, so a re-run is safe. The statement is Django's own
  (`Index.create_sql`), so every part the index declares is built: order,
  condition, `INCLUDE`, operator classes, method, expressions. An index that
  exists under the name is kept as it is, so a wrong one needs a migration
  that drops it first.

Plain `AddIndex` stays fine on new or small tables.

## Unique constraints on live tables

`AddConstraint` builds a unique constraint with the same plain
`CREATE UNIQUE INDEX`, and so blocks writes the same way. Postgres has no
`NOT VALID` for uniqueness (`AddConstraintNotValid` is for CHECK
constraints), and a *partial* unique index cannot be attached afterwards
with `ADD CONSTRAINT ... USING INDEX`, so the concurrent index build IS the
constraint. Django already builds a conditional `UniqueConstraint` as exactly
that index. For a live table:

- Set `atomic = False` on the migration, and keep the constraint alone in
  it, as for an index (above).
- Use `core.db.migration_operations.AddUniqueConstraintAdaptively(model_name,
  constraint)`. The constraint needs a `condition` (Django builds one without
  as an `ALTER TABLE`, which this operation refuses). Same adaptive build as
  `AddIndexAdaptively`: `CONCURRENTLY` outside a transaction, plain inside one
  (a tenant being provisioned), `statement_timeout` lifted, an INVALID
  leftover dropped first, `IF NOT EXISTS`.
- **Existing duplicates abort it, loudly, before anything is built.** A
  concurrent unique build that meets a duplicate fails half way and leaves
  an INVALID index; the operation counts them first and raises an
  `IntegrityError` naming the duplicated values (for a constraint over
  expressions, the id of one row of each group: the value may be a person's
  address) and the schema, having changed nothing. The PreSync hook stops before the new image rolls, so the
  old pods keep serving. It never deletes or merges rows: which of two rows is
  the real one is a person's call. Fix the data, then re-run.
- **A duplicate that arrives after the count still fails the build** (the old
  pods keep inserting while it runs), and `CREATE INDEX CONCURRENTLY` leaves an
  INVALID index when it fails. A failed build outside a transaction drops its
  own leftover (`DROP INDEX CONCURRENTLY IF EXISTS`) before re-raising the
  build's error, so nothing keeps costing writes until someone retries; the
  next run also drops any leftover first.
- Check production for duplicates before the release that ships it, with the
  `GROUP BY ... HAVING count(*) > 1` query in the migration's docstring
  (`order` `0069_order_payment_id_unique` is the worked example).

## A migration waits 3 seconds for a lock

Almost every schema change (`ADD COLUMN`, `ADD CONSTRAINT`, `SET DEFAULT`)
asks for an `ACCESS EXCLUSIVE` lock on its table. While it waits for a
transaction a serving pod has open there, every later query on the table
queues behind it, reads included, so the wait is an outage of the table. The
migrate command every `migrate_schemas` run uses
(`core.db.migrate_command.Command`) therefore sets `lock_timeout` for its
whole run: `DB_MIGRATION_LOCK_TIMEOUT_MS` (`src/settings/database.py`,
default 3000). Without it the only bound was the session's 30 s
`statement_timeout`.

- A statement that cannot get its lock in time fails with `canceling
  statement due to lock timeout`, and the migration rolls back. The PreSync
  Job runs the hook again after a pause (its `backoffLimit`), and the next
  attempt resumes after the last migration that committed. The preflight runs
  again too. In a schema with a record of the release that serves, it judges
  the whole deploy from that release, as on the first attempt: what that
  attempt committed is not the serving release's. In a schema without one
  (before the first PostSync hook, or a store created since the last), it
  judges from what the schema has applied, so it can refuse a migration that
  builds on what the failed attempt committed; the way on is under "What it
  judges against" below. When every
  attempt fails the sync stops, the old pods keep serving, and Argo CD does
  not retry the same commit: find what holds the lock (`pg_blocking_pids`,
  a long report or a dump) and sync again.
- It bounds row locks too, so a data migration that meets a row a pod holds
  fails the same way. Write it so that a second run is safe.
- `CREATE INDEX CONCURRENTLY` and `DROP INDEX CONCURRENTLY` wait for every
  write open on the table, and PostgreSQL applies the timeout to those waits.
  They block nobody meanwhile, and a build cut short leaves an INVALID index,
  so `AddIndexAdaptively` and `AddUniqueConstraintAdaptively` lift it around
  the concurrent statement. A migration that writes its own `CONCURRENTLY`
  statement must do the same.

## The release still serving reads the new schema

The Argo CD PreSync hook (`prepare-helm/templates/job.yaml` in the
infrastructure repository) runs `migrate_schemas` BEFORE the new image
rolls. Until the last old backend and Celery pod exits, the previous
release queries the migrated schema — from the moment each schema's
migrations commit, through the rest of the hook and the rollout.

`manage.py prepare_release`
(`src/core/management/commands/prepare_release.py`) starts Django once and
runs these commands in order, each as `manage.py` would run it alone. It is
the one command the hook's job runs.

| Step | Command | When it fails |
|---|---|---|
| 0 | `migration_preflight` | the deploy stops |
| 1 | `migrate_schemas` | the deploy stops |
| 2 | `check_store_settings` | the deploy stops |
| 3 | `collectstatic --noinput` | the deploy stops |
| 4 | `meilisearch_apply_settings --all-tenants` | said, and the deploy goes on |
| 5 | `backfill_recommendation_slots` | said, and the deploy goes on |
| 6 | `mark_migrations_may_serve` | the deploy stops |

Each step prints `[prepare] step N/6: <command>`, and a failed one names
itself. A step that stops the deploy ends the run with that command's own
error and exit status; the Job then runs the whole command again. A step that
finds no store has nothing to do and stops nothing. Between
steps the database sessions are closed and the connection returns to the
`public` schema, so no step inherits another's session settings, locks or
active schema. The system checks run once, before step 0.

`manage.py after_release` (`src/core/management/commands/after_release.py`) is
its other half: the one command of the PostSync hook's job
(`prepare-helm/templates/record-serving-job.yaml`), which runs once every
resource of the sync is healthy, so the new release already serves. The same
runner (`src/core/management/release_steps.py`) and the same rules, its lines
start with `[after]`:

| Step | Command | When it fails |
|---|---|---|
| 0 | `record_serving_migrations` | the sync fails, though the release already serves: the next deploy is judged from this record, so make it first |
| 1 | `rebuild_page_text --all-tenants --stale` | said, and the deploy goes on ([`docs/builder/brain.md`](builder/brain.md)) |

A new step belongs here only when it needs the new release to serve, and is a
gate only when the next deploy depends on it.

The Django ORM names every column in its SELECT and INSERT, so:

- **a column or table that disappears** breaks the old code
  (`RemoveField`, `DeleteModel`, `RenameField`, `RenameModel`,
  `AlterModelTable`, an `AlterField` that changes `db_column`);
- **a NOT NULL column added to an existing table without `db_default`**
  breaks the old INSERTs. `AddField(..., default=...)` is not enough:
  Django sets the default for the backfill and drops it straight after
  `ADD COLUMN`. Only `db_default` stays in the database;
- **an existing column made NOT NULL without `db_default`** breaks old
  writes that still send NULL;
- **a constraint added to an existing table** (a CHECK, a unique or an
  exclusion constraint, a foreign key, `unique=True`, `unique_together`)
  breaks any old write it forbids. `NOT VALID` does not help: PostgreSQL skips
  only the rows already there and checks every new one. A field brings its own
  when it changes: `IntegerField` to `PositiveIntegerField` is a CHECK, a
  `db_constraint=False` that goes is a foreign key.

An added nullable column, or one with `db_default`, is safe: the old code
never names it. The exception is a unique column whose default is the same for
every row: the second row the old code writes collides with the first. Leave
it nullable without a default, and its unique constraint can ship in the same
deploy: the old code's rows hold NULL, and NULLs do not collide. It has to
stay so: making the column NOT NULL, or giving it a default, is for the next
release, so Django's recipe for a unique field (add it nullable, fill it, make
it NOT NULL) takes two.

### The rule

A migration may only add. Anything that removes, renames or tightens
ships in two releases:

1. **Release N (expand).** The code stops reading and writing the old
   shape. The migration takes it out of Django's STATE only, with
   `SeparateDatabaseAndState(state_operations=[...], database_operations=[])`,
   and first gives every column the new code stops supplying a
   `db_default` or `null=True`, so the new code's INSERTs still work.
   A new NOT NULL column carries `db_default`.
2. **Release N+1 (contract), once N is what production runs.** A
   `RunSQL` does the physical `DROP`, and the migration declares which
   expand migration it finishes:

   ```python
   class Migration(migrations.Migration):
       contract_of = [("page_config", "0025_navigation_drop_json_from_state")]
       operations = [
           migrations.RunSQL(
               "ALTER TABLE page_config_navigationmenu "
               "DROP COLUMN IF EXISTS items",
               reverse_sql="ALTER TABLE page_config_navigationmenu "
               "ADD COLUMN items jsonb NULL",
           ),
       ]
   ```

   `RemoveField` cannot do that step: the field left the state in N.

`page_config` 0025/0026 is the worked precedent (0026 predates
`contract_of`). For a drop with no data to move, see `order` 0154/0155.
0154 gives `is_deleted` a database default of false and removes it and
the nullable `deleted_at` from Django's state. 0155 drops both columns.
Reversing 0155 restores the columns and the index on `is_deleted`.

**A constraint is a contract too.** Release N writes only rows that obey it;
release N+1 repairs the rows the pods before N wrote during N's rollout, in a
data migration of its own, and then adds the constraint in a migration that
declares `contract_of` a migration of N. Where N shipped no migration of its
own for it, or the serving code obeys the constraint already (a CHECK
replaced by a wider one), name the newest migration that release applied: the
declaration says "the release that applied this one never writes a row the
constraint forbids", which no tool can check, so check it in review.

### Enforcement: `migration_preflight`

`manage.py migration_preflight` (`src/core/db/migration_safety.py`) checks
every schema `migrate_schemas` would touch — `public` and every tenant
row — against the migrations of the release that serves it (below).
`makemigrations --check` keeps each release's models equal to its migration
state, so the state of those migrations IS the serving release's model
state. A pending operation blocks when its database effect removes, renames
or tightens a (table, column) that exists there, or adds a constraint to such
a table. It runs:

- **in CI** (the `Migration Check` job): the database is migrated at the
  base commit, then the head's preflight judges the pending migrations,
  then the head migrates on top;
- **as step 0 of the PreSync hook**, before `migrate_schemas`. A failure
  stops the sync before any DDL runs, and the old pods keep serving.

**What it judges against.** A deploy migrates before its pods roll, so what a
schema has applied is the serving release's only while no deploy is half done.
An attempt that stopped after committing some migrations (a lock timeout) or a
hook that failed after `migrate_schemas` (`check_store_settings`,
`collectstatic`) leaves migrations applied that no pod has: the release before
still serves. A hook that passed starts a rolling update, which can stall with
new pods serving beside old ones, or finish while another resource keeps the
sync from becoming healthy; a rollback of the image leaves the newer release's
migrations applied while the older one serves. So each schema keeps two
records, in tables of its own kept out of the migration state like
`django_migrations` (`src/core/db/serving_migrations.py`):

- **the record** (`serving_migrations`): `manage.py record_serving_migrations`
  is the first step of the Argo CD PostSync hook (`after_release`, above),
  which runs only once every resource of the sync is healthy, and writes what its own migration files name of what
  the schema has applied (the rows of `django_migrations`, a squash's
  originals included). It also clears the markers below: the release that
  serves is confirmed, and no older pod is left.
- **the markers** (`serving_migrations_unconfirmed`): `manage.py
  mark_migrations_may_serve` runs as the PreSync hook's last step, after
  every migration step finished, and adds a marker with the same content for
  its own files. From then on its pods may serve, beside the old ones or
  alone, until a PostSync hook confirms a release. A hook that stopped part
  way writes none.

Both writers hold one advisory lock and write every schema in one
transaction, each schema in a savepoint, and a schema whose store was
deleted meanwhile, before or during its write, is skipped. The preflight
holds the writers' lock shared for the whole read, at session level and
outside any transaction, so no write commits meanwhile (the first record of
a schema, its tables included, is seen whole or not at all).
It judges the whole plan once from the record (the schema's rows, less every
migration it has a file for that the record lacks, with Django's squash
rules run on the rest, so a squash of migrations the record names counts as
applied) and once from each pending marker, and blocks on every finding of any of them.
So in a schema with a record, a retry after a half-done attempt is judged
from the release that serves, as the first attempt was: before, it took the first attempt's column for one
the serving release writes and refused the unique constraint built on it in
the next migration (`notification` 0021 and 0022, `order` 0107 and 0108). A
release whose hook passed counts as serving until confirmed or replaced: a
plain drop, a NOT NULL or a constraint on a column it added is refused, and
so is a contract naming an expand that only a failed deploy applied. A schema
without a record (none written yet, a store provisioned since) is judged
against what it has applied, as before the record existed, and so is a retry
there: a migration that builds on what the failed attempt committed is
refused (`notification` 0021 then 0022), although nothing that serves writes
to it. The old pods keep serving meanwhile. If the release that serves has
`record_serving_migrations` (a store provisioned since the last PostSync
hook), run it in a pod of that release, as the PostSync runbook in
`grooveshop-infrastructure/docs/deploying.md` does, then sync again: the
retry is then judged from that release. If it has not (the first deploy with
the hooks), read the refused migration: when it builds only on what the
failed attempt committed, ship the commit again with `accepted_downtime` on
it, saying so. The preflight itself writes nothing. Each
schema's line counts what it has applied that the release of its record does
not have, and the markers it was judged from as well: `public: 2 pending, 1
applied that the serving release does not have; judged too from 1 release(s)
that may serve, unconfirmed`.

Until a PostSync hook records the release that serves, every later deploy is
judged from its marker too: a contract naming an expand of the release that
serves reads as pending in the same deploy. After the PostSync hook failed,
or a sync that failed on another resource's health, run `manage.py
record_serving_migrations` in a pod of the release that serves (once its
rollout finished) before any further deploy; the runbook is in
`grooveshop-infrastructure/docs/deploying.md`.

Because it compares against the database rather than the git history,
it also catches a deploy that skips a release: pinning production from
N-1 straight to N+1 leaves the expand migration pending next to its
contract, and `contract_of` refuses that. Deploy N first.

What it decides:

- tables and columns the serving state does not have are always safe,
  so a fresh schema (`tenant_create`, CI, the test database) passes;
- `SeparateDatabaseAndState` is judged by its `database_operations`;
- operations the router keeps out of a schema are ignored there (a
  TENANT_APPS drop never blocks `public`);
- a constraint on a table that exists needs `contract_of`: `AddConstraint`,
  `AddConstraintNotValid`, `AddUniqueConstraintAdaptively`, a new
  `unique_together` set, an `AlterField` that brings `unique=True`, a CHECK
  or a foreign key, an `AddField` with `unique=True` and one default for
  every row, and `RunSQL` with `ADD CONSTRAINT` (or an unnamed one),
  `CREATE UNIQUE INDEX` or a new column that carries a `CHECK`, a `NOT NULL`
  with nothing to fill it, or a `UNIQUE` over one default;
- a unique constraint Django's own operations add needs none when one of its
  columns is new in this deploy, nullable and without a default (`order` 0107
  and 0108), for as long as the same deploy leaves the column so; `RunSQL`
  gets no such reading;
- `RunSQL` that drops, renames or sets NOT NULL needs `contract_of` as well.
  Every migration a `contract_of` names must have been applied by an EARLIER
  deploy. A table or column it drops or renames must also be out of the
  serving state: an expand that dual-writes the old column keeps it in the state, so its
  contract is one release further away (`shipping` 0025, 0027);
- `RunPython`, column type changes and SQL a `DO` block builds as a string
  (`EXECUTE '...'`) are not classified: review them.

**Escape hatch.** `accepted_downtime = "<reason>"` on a migration prints
its findings as `ACCEPTED` and does not block. Use it only for an
agreed maintenance window; the reason is the record.

### Worked example: the shared SEO columns

v3.77.0 moved `seo_title` / `seo_description` / `seo_keywords` from the
shared rows onto the parler translations in one release (`blog`
0035–0037, `page_config` 0028–0030, `product` 0044–0046). Step 1's
`RenameField seo_title → shared_seo_title` was a real
`ALTER TABLE ... RENAME COLUMN`, so the previous release's
`SELECT ... "seo_title"` failed with `column ... does not exist` for the
length of the rollout; `product` 0046 also dropped
`historicalproduct.seo_*`, which every old Product save writes. The
translated columns were added without `db_default` as well. The
preflight blocks all three.

The migrations as shipped keep that unsafe shape (0035 still contains
the `RenameField`). The safe shape they should have had is below; the
`0038` contract step is illustrative, since `blog` 0038 is now
`0038_rich_text_field`.

Parler refuses a translated field with the shared model's field name,
so the shared field has to leave the state name before the translated
one arrives — in STATE only:

- **Release N, 0035:** a real `AlterField` giving each shared column
  `db_default=""` (the new code no longer writes it); then
  `SeparateDatabaseAndState(database_operations=[], state_operations=[
  RenameField("blogpost", "seo_title", "shared_seo_title"),
  AlterField("blogpost", "shared_seo_title",
  CharField(..., db_column="seo_title"))])`, so the column keeps its
  name; then `AddField` of the translated fields with `default=""` and
  `db_default=""`. The `historicalproduct` columns leave the state the
  same way.
- **Release N, 0036:** the copy, unchanged.
- **Release N, 0037:** `SeparateDatabaseAndState(state_operations=[
  RemoveField(... "shared_seo_*")], database_operations=[])`.
- **Release N+1, 0038:** `contract_of = [("blog", "0037_...")]`; a
  `RunSQL` that re-copies whatever the old pods wrote to the shared
  columns during N's rollout into still-empty translations, then
  `ALTER TABLE blog_blogpost DROP COLUMN IF EXISTS seo_title, ...`.

### Worked example: renaming a django-money field

`Order.paid_amount` → `amount_due` (`order` 0070, contract `order` 0071,
shipped) is a rename over two releases. In the expand step the new
`MoneyField` is `AddField(db_default=...)`, but the companion `*_currency`
column is a second field django-money builds itself, with no
`db_default`, so a plain `AddField` of it is NOT NULL without a default
and the preflight blocks it (Django also drops its default right after
`ADD COLUMN`). Add it as
`SeparateDatabaseAndState(state_operations=[AddField(CurrencyField(...))],
database_operations=[RunSQL("ALTER TABLE ... ADD COLUMN ..._currency
varchar(3) NOT NULL DEFAULT 'EUR'")])`: the default stays in the database
and the state matches what the model declares. Copy the old values with a
`RunSQL` `UPDATE`, then take the old amount and currency fields out of
STATE with another `SeparateDatabaseAndState` (both were nullable, so the
new code's INSERTs still work). The contract step (`order` 0071) declares
`contract_of = [("order", "0070_order_amount_due")]`, re-copies whatever
the previous release wrote while it still served (`UPDATE ... SET
amount_due = paid_amount ... WHERE amount_due = 0 AND paid_amount > 0`)
and drops both old columns in one `RunSQL`; its `reverse_sql` re-adds
them nullable, without values.

A renamed field is also an API contract change. Clients generated from
the previous schema (the Nuxt storefront's Zod schemas, the agent
gateway's DTOs) require the old name, so release N keeps emitting it as a
deprecated alias of the new one (`@extend_schema_serializer(
deprecate_fields=[...])`, and `"deprecated": True` in a hand-written
`extend_schema_field` dict) and release N+1, shipped only after those
clients read the new name, removes it together with the old columns (the
`paidAmount` removal shipped with `order` 0071).

### The re-copy in a contract step

Release N writes only the new column, while the pods before N keep writing
the old one until the rollout ends. Release N+1 re-copies those values before
the drop, and nothing in the row says which release wrote last (both move
`updated_at`). A re-copy guarded by the values themselves is safe only when
all of these hold, checked in the code of both releases:

- the release before N writes the column only when it inserts the row, and
  never updates it;
- the new code never writes the new column's default over a copied value;
- the `WHERE` asks for both halves: the new column still holds its default,
  and the old one holds a value the new code's INSERTs cannot have left there
  (they leave its `db_default` or NULL). `order` 0071 does:
  `amount_due = 0 AND paid_amount > 0`.

Anything else needs a design decision before N ships: a column the release
before N also updates, a column where a stale or default value read during the
rollout does harm (stock, payment state), and a move to another table (rows
the old pods insert after the copy are missing from it, and rows they delete
stay). `order` 0071 is the shape of the SQL, not a template for such a
column: the release before 0070 also updated `paid_amount` when points were
redeemed, and that re-copy does not catch those updates.

### Rollback

After a contract migration runs, the image can roll back to N, not to
N-1: N-1 still reads the dropped columns.

After N+1 -> N, N+1's migrations stay applied while N's pods serve. The
rollback's PreSync hook marks N's files, and its PostSync hook records it, so
the next deploy judges N+1's migrations again from N, and a contract N+2
carries that names an expand of N+1 is refused until N+1 serves again. When
the rollback's PostSync hook fails, the record still names N+1, but N's
marker stays pending and refuses that contract the same way.

A release that has `record_serving_migrations` and no `after_release` fails the
PostSync job with `Unknown command` while its pods serve: the rollback's
infrastructure commit gives the job the older command back.

A release older than the first one that ships `record_serving_migrations`
and `mark_migrations_may_serve` (v3.311.0, grooveshop-django-api #1150)
cannot run the hooks that call them: its PreSync Job fails with `Unknown
command` and the rollback never rolls out. So a rollback to it takes those
hook steps out in the same infrastructure commit as the pin
(`grooveshop-infrastructure/docs/deploying.md`). Rolled back to it, the
record and markers still describe the newer release, and the next deploy
would be judged from that: once the current release serves again with the
hooks back, they record what serves. Deploy nothing that carries a contract
before that.