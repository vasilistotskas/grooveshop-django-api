# Migration Safety Rules

Read this before you write, review or ship a migration. A deploy migrates while the previous release still
serves, and `migration_preflight` refuses the migrations that would break it.

## The rule

**A migration may only add.** Anything that removes, renames or tightens ships in two releases
([how](#ship-it-in-two-releases)). An API response field follows its own rule: see "API fields" in
`AGENTS.md`.

Also:

- Give a data migration a migration of its own ([why](#a-stores-schema-is-migrated-inside-one-transaction)).
- Build an index on a large or live table concurrently ([how](#index-additions-on-large-tables)).
- Make a data migration safe to run twice: a lock timeout rolls it back and the hook runs again.

## The release still serving reads the new schema

The Argo CD PreSync hook runs `migrate_schemas` before the new image rolls
(`prepare-helm/templates/job.yaml` in `grooveshop-infrastructure`). Until the last old backend and Celery pod
exits, the previous release queries the migrated schema.

The Django ORM names every column in its `SELECT` and `INSERT`, so these break the old code:

- **A column or table that disappears:** `RemoveField`, `DeleteModel`, `RenameField`, `RenameModel`,
  `AlterModelTable`, an `AlterField` that changes `db_column`.
- **A NOT NULL column added to an existing table without `db_default`.** `AddField(default=...)` is not enough:
  Django drops the default right after `ADD COLUMN`. Only `db_default` stays in the database.
- **An existing column made NOT NULL without `db_default`:** old writes may still send NULL.
- **A constraint added to an existing table** (CHECK, unique, exclusion, foreign key, `unique=True`,
  `unique_together`). It rejects old writes. `NOT VALID` only spares existing rows. A field can bring one:
  `IntegerField` to `PositiveIntegerField` is a CHECK, and dropping `db_constraint=False` is a foreign key.

An added nullable column, or one with `db_default`, is safe. One exception:

- A unique column whose default is the same for every row collides on the second old insert. Leave it nullable
  with no default. Its unique constraint can then ship in the same deploy, since NULLs do not collide.
- Making it NOT NULL, or giving it a default, waits for the next release. So Django's recipe for a unique
  field (add nullable, fill, make NOT NULL) takes two releases.

## Ship it in two releases

1. **Release N (expand).** The code stops reading and writing the old shape. The migration removes it from
   Django's state only: `SeparateDatabaseAndState(state_operations=[...], database_operations=[])`. First give
   every column the new code stops writing a `db_default` or `null=True`. A new NOT NULL column has
   `db_default`.
2. **Release N+1 (contract), once N is what production runs.** A `RunSQL` does the physical change and
   declares which expand migration it finishes. `RemoveField` cannot: the field left the state in N.

```python
class Migration(migrations.Migration):
    contract_of = [("page_config", "0025_navigation_drop_json_from_state")]
    operations = [
        migrations.RunSQL(
            "ALTER TABLE page_config_navigationmenu DROP COLUMN IF EXISTS items",
            reverse_sql=(
                "ALTER TABLE page_config_navigationmenu "
                "ADD COLUMN items jsonb NULL"
            ),
        ),
    ]
```

`page_config` 0025 and 0026 are the worked precedent; 0026 predates `contract_of`.

For a drop with no data to move, see `order` 0154 and 0155. 0154 gives `is_deleted` a database default and
removes it and `deleted_at` from state. 0155 drops both columns, and reversing it restores them and the index.

### Constraints take two releases too

1. Release N writes only rows that obey the constraint.
2. Release N+1 repairs, in a data migration of its own, the rows the old pods wrote during N's rollout.
3. Then it adds the constraint, in a migration that declares `contract_of` a migration of N.

If N shipped no migration for it, or the serving code already obeys it (a CHECK replaced by a wider one), name
the newest migration that release applied. The declaration says that release never writes a row the
constraint forbids. No tool can check that, so check it in review.

### The re-copy in a contract step

Release N writes only the new column, while the pods before N keep writing the old one until the rollout ends.
N+1 re-copies those values before the drop. Nothing in the row says which release wrote last. A re-copy guarded
by the values is safe only when all of these hold, checked in the code of both releases:

- the release before N writes the column only when it inserts the row, and never updates it;
- the new code never writes the new column's default over a copied value;
- the `WHERE` asks for both halves: the new column holds its default, and the old one holds a value the new
  code's inserts cannot have left (they leave its `db_default` or NULL).

Anything else needs a design decision before N ships: a column the old release also updates, a column where a
stale or default value read during the rollout does harm (stock, payment state), or a move to another table
(rows inserted after the copy are missing, and rows deleted there stay).

`order` 0071 shows the SQL shape (`amount_due = 0 AND paid_amount > 0`). It is not a template: the release
before 0070 also updated `paid_amount` when points were redeemed, and the re-copy misses those updates.

### Example: moving shared fields to translations

The shared `seo_title` columns move onto the parler translations. Parler refuses a translated field with the
shared field's name, so the shared field leaves the state name before the translated one arrives.

| Release | Migration | What it does |
|---|---|---|
| N | 1 | A real `AlterField` giving the shared column `db_default=""`. Then state only: `RenameField("seo_title", "shared_seo_title")` and an `AlterField` with `db_column="seo_title"`. Then `AddField` of the translated fields with `default=""` and `db_default=""`. The `historicalproduct` columns leave state the same way |
| N | 2 | Copy the data |
| N | 3 | Remove `shared_seo_*` from state only |
| N+1 | 4 | `contract_of` migration 3. A `RunSQL` re-copies what the old pods wrote during N's rollout into still-empty translations, then `DROP COLUMN IF EXISTS` |

**Do not copy `blog` 0035-0037, `page_config` 0028-0030 or `product` 0044-0046.** They shipped the unsafe shape
(a real `RENAME COLUMN`), and the preflight refuses it.

### Example: renaming a django-money field

`Order.paid_amount` became `amount_due` (`order` 0070, contract `order` 0071).

1. Add the `MoneyField` with `AddField(db_default=...)`.
2. The companion `*_currency` column is a second field django-money builds, with no `db_default`, so a plain
   `AddField` of it is refused. Add it with `SeparateDatabaseAndState`: state `AddField(CurrencyField(...))`,
   database `RunSQL("ALTER TABLE ... ADD COLUMN ..._currency varchar(3) NOT NULL DEFAULT 'EUR'")`.
3. Copy the old values with a `RunSQL` `UPDATE`.
4. Remove the old amount and currency fields from state. Both were nullable, so new inserts still work.
5. In the next release, `contract_of = [("order", "0070_order_amount_due")]` re-copies, then drops both columns in
   one `RunSQL`. Its `reverse_sql` adds them back nullable, without values.

A renamed field is also an API contract change. Generated clients (the storefront's Zod schemas, the gateway's
DTOs) require the old name. So release N still emits it as a deprecated alias
(`@extend_schema_serializer(deprecate_fields=[...])`, or `"deprecated": True` in a hand-written
`extend_schema_field` dict), and N+1 removes it once the clients read the new name.

## Index additions on large tables

A plain `CREATE INDEX` (what `AddIndex` emits) takes a `SHARE` lock for the whole build: every write blocks. On a
large or live table that is an outage, so build the index concurrently. Plain `AddIndex` is fine on new or
small tables.

- Set `atomic = False` and give the index a migration of its own. Without a transaction each operation commits
  as it runs. An `AddField` beside a build that fails stays applied while the migration is unrecorded, and the
  retry's `ADD COLUMN` fails. Put the column in an atomic migration before it (`order` 0107 and 0108).
- Use `core.db.migration_operations.AddIndexAdaptively(model_name, index)`, never Django's
  `AddIndexConcurrently`. That one refuses to run inside the caller's transaction, and a new store replays all
  migrations inside one.

`AddIndexAdaptively`:

- builds `CONCURRENTLY` when no transaction is open (the PreSync job), and a plain index inside one (a new,
  empty store);
- lifts `statement_timeout` for the build, drops an INVALID leftover first and uses `IF NOT EXISTS`, so a re-run
  is safe;
- emits Django's own statement, so every part of the index is built. An index that already exists under the
  name is kept as it is, so a wrong one needs a migration that drops it first.

## Unique constraints on live tables

`AddConstraint` builds a unique constraint with a plain `CREATE UNIQUE INDEX`, which blocks writes the same way.
Uniqueness has no `NOT VALID`, and a partial index cannot be attached later with `USING INDEX`, so the
concurrent build is the constraint.

- Set `atomic = False` and keep the constraint alone in the migration.
- Use `AddUniqueConstraintAdaptively(model_name, constraint)`. It needs a `condition`: Django builds a constraint
  without one as `ALTER TABLE`, which the operation refuses. It adapts like `AddIndexAdaptively`.
- **Existing duplicates abort it before anything is built.** The operation counts them and raises
  `IntegrityError` naming the schema and the duplicated values (for expressions, one row id per group: the value
  may be an address). It never merges or deletes rows: which one is real is a person's call. Fix the data and
  run again.
- A duplicate inserted after the count fails the build. A failed build outside a transaction drops its own
  INVALID index before it re-raises, and the next run drops any leftover.
- Check production for duplicates before the release, with the `GROUP BY ... HAVING count(*) > 1` query in the
  migration's docstring (`order` 0069 is the example).

## A migration waits 3 seconds for a lock

Most schema changes take `ACCESS EXCLUSIVE`. While one waits for a transaction a serving pod holds, every later
query on the table queues behind it, so the wait is an outage of that table. Every `migrate_schemas` run sets
`lock_timeout` to `DB_MIGRATION_LOCK_TIMEOUT_MS` (default 3000) through `core.db.migrate_command.Command`
(`TENANT_BASE_MIGRATE_COMMAND`).

- A statement that cannot get its lock fails with "canceling statement due to lock timeout", and the migration
  rolls back. The Job runs again after a pause (`backoffLimit`) and resumes after the last committed migration.
- When every attempt fails, the sync stops, the old pods keep serving and Argo CD does not retry the commit.
  Find what holds the lock (`pg_blocking_pids`, a long report, a dump) and sync again.
- Row locks are bounded too, so write data migrations so that a second run is safe.
- `CREATE` and `DROP INDEX CONCURRENTLY` wait for every open write, and the timeout applies to those waits.
  They block nobody, and a cut build leaves an INVALID index, so the two adaptive operations lift it. A
  migration that writes its own `CONCURRENTLY` statement must do the same.

## A store's schema is migrated inside one transaction

A deploy commits each migration on its own. Provisioning a store does not: `Tenant.save()`
(`auto_create_schema`, used by `tenant_create` and the platform admin) replays the whole history inside the
caller's transaction. So no migration commits there.

- Django's foreign keys are `DEFERRABLE INITIALLY DEFERRED`, and PostgreSQL refuses to `ALTER` a table whose
  checks are still queued ("pending trigger events"). The migrate command settles those checks after each
  migration.
- It settles between migrations, not inside one. A data migration needs its own migration: Django builds an
  added column's index and foreign key when the schema editor closes, after the `RunPython` wrote rows.
- No concurrent index build is possible there; the adaptive operations handle it.

Tests: `tests_mt/test_provisioning_in_one_transaction.py`. The migration tests settle the same way
(`tests/utils/migrations.py`).

## What runs at deploy

Each hook runs one command that starts Django once. A **gate** that fails stops the run with that command's
error and exit status. A step that only reports is logged and the run goes on. A step that finds no store does
nothing. Database sessions are closed between steps, and system checks run once, before step 0.

**PreSync:** `manage.py prepare_release`. Lines start with `[prepare] step N/6`. A stopped run makes the Job run
the whole command again.

| Step | Command | On failure |
|---|---|---|
| 0 | `migration_preflight` | stops |
| 1 | `migrate_schemas` | stops |
| 2 | `check_store_settings` | stops |
| 3 | `collectstatic --noinput` | stops |
| 4 | `meilisearch_apply_settings --all-tenants` | reports |
| 5 | `backfill_recommendation_slots` | reports |
| 6 | `mark_migrations_may_serve` | stops |

**PostSync:** `manage.py after_release`, which runs once every resource of the sync is healthy, so the new
release serves. Lines start with `[after]`.

| Step | Command | On failure |
|---|---|---|
| 0 | `record_serving_migrations` | the sync fails, though the release serves. Make the record before the next deploy |
| 1 | `rebuild_page_text --all-tenants --stale` ([builder](builder/brain.md)) | reports |

Add a step to `after_release` only when it needs the new release to serve, and make it a gate only when the next
deploy depends on it.

## Enforcement: `migration_preflight`

`manage.py migration_preflight` (`src/core/db/migration_safety.py`) checks every schema `migrate_schemas` would
touch, `public` and every store. It compares the pending migrations with the models of the release that serves
the schema. It runs in CI (the Migration Check job, [CI](ci.md)) and as step 0 of PreSync, before any DDL, so a
refusal leaves the old pods serving. It writes nothing.

It blocks a pending operation whose database effect removes, renames or tightens a table or column the serving
release has, or adds a constraint to such a table.

### What it judges against

A schema can have migrations applied that no pod has (a half-done deploy, a hook that failed after
`migrate_schemas`), or newer ones than a rolled-back image. So each schema keeps two records in tables of its
own, outside the migration state (`src/core/db/serving_migrations.py`):

| Record | Written by | Means |
|---|---|---|
| `serving_migrations` | `record_serving_migrations` (PostSync): what the serving release's files name of what the schema applied, squash originals included | That release serves. It also clears the markers |
| `serving_migrations_unconfirmed` (markers) | `mark_migrations_may_serve` (last PreSync step), for its own files | These pods may serve, beside the old ones or alone, until a PostSync hook confirms a release. A hook that stopped part way writes none |

The preflight judges the whole plan once from the record and once from each pending marker, and blocks on any
finding. Writers hold one advisory lock and write all schemas in one transaction, skipping a deleted store;
the preflight holds it shared while it reads.

- A release whose hook passed counts as serving until confirmed or replaced. A drop, NOT NULL or constraint on
  a column it added is refused, and so is a contract naming an expand that only a failed deploy applied.
- A schema with a record judges a retry from the release that serves, as the first attempt did.
- A schema without one (before the first PostSync hook, or a store made since) judges from what it has applied.
  There a retry can refuse a migration that builds on what the failed attempt committed, though nothing
  serves that. If the serving release has `record_serving_migrations`, run it in a pod of that release (the
  PostSync runbook in `grooveshop-infrastructure/docs/deploying.md`) and sync again. If not, check that the
  refused migration builds only on the failed attempt, then ship it with `accepted_downtime` saying so.
- After a PostSync hook fails, or a sync fails on another resource's health, run `record_serving_migrations` in
  a pod of the serving release, once its rollout finished, before the next deploy. Until then every deploy is
  judged from the marker too, and a contract naming an expand of that release is refused.
- The preflight compares with the database, not git history, so it also catches a skipped release: pinning
  production from N-1 to N+1 leaves the expand pending beside its contract, which is refused. Deploy N first.

Each schema's line counts what it has applied that the record's release lacks, and the markers judged:
`public: 2 pending, 1 applied that the serving release does not have; judged too from 1 release(s) that may serve,
unconfirmed`.

### What it decides

- Tables and columns the serving state lacks are always safe, so a fresh schema (`tenant_create`, CI, the test
  database) passes.
- `SeparateDatabaseAndState` is judged by its `database_operations`.
- Operations the router keeps out of a schema are ignored there, so a store-table drop never blocks `public`.
- A constraint on an existing table needs `contract_of`. That covers `AddConstraint`,
  `AddConstraintNotValid`, `AddUniqueConstraintAdaptively`, a new `unique_together`, an `AlterField` that adds
  `unique=True`, a CHECK or a foreign key, and an `AddField` with `unique=True` and one default for all rows. It
  also covers `RunSQL` with `ADD CONSTRAINT`, `CREATE UNIQUE INDEX`, or a new column with a `CHECK`, an unfillable
  `NOT NULL` or a `UNIQUE` over one default.
- A unique constraint Django's own operations add needs none when one of its columns is new in this deploy,
  nullable and without a default (`order` 0107 and 0108), as long as the deploy leaves it so. `RunSQL` gets no
  such reading.
- `RunSQL` that drops, renames or sets NOT NULL needs `contract_of`, and every migration it names was applied by
  an earlier deploy. A table or column it drops or renames must also be out of the serving state. An expand
  that dual-writes keeps it in state, so its contract is one release further away (`shipping` 0025, 0027).
- `RunPython`, column type changes and SQL a `DO` block builds as a string (`EXECUTE`) are not classified. Review
  them.

**Escape hatch:** `accepted_downtime = "<reason>"` on a migration prints its findings as `ACCEPTED` and does not
block. Use it only for an agreed maintenance window; the reason is the record.

## Rollback

After a contract migration, the image can roll back to N, not to N-1, which still reads the dropped columns.

- After N+1 to N, N+1's migrations stay applied while N serves. The rollback's PreSync hook marks N's files and
  its PostSync hook records them, so the next deploy judges N+1's migrations from N. A contract of N+2 that
  names an expand of N+1 is refused until N+1 serves again. If the rollback's PostSync hook fails, the record
  still names N+1, but N's marker refuses that contract the same way.
- A release before v3.379.0 has no `after_release`. Its PostSync Job fails with `Unknown command` while its
  pods serve, so the rollback's infrastructure commit gives the job the older command back.
- A release before v3.311.0 has neither `record_serving_migrations` nor `mark_migrations_may_serve`. Its PreSync
  Job fails and the rollback never rolls out. Take those hook steps out in the same infrastructure commit as
  the pin (`grooveshop-infrastructure/docs/deploying.md`). The records then describe the newer release. Once
  the current release serves with the hooks back, it records what serves. Deploy no contract before that.
- A release before v3.341.0 has no `prepare_release`: see "Rolling Django back past `prepare_release`" in that
  runbook.
