---
name: migration-safety-audit
description: >
  Audit Django migrations for backwards-compatibility under the Argo CD PreSync
  hook deploy model (schema lands BEFORE new code rolls out). Use after
  generating a migration, before committing one, when reviewing a PR that
  touches `src/*/migrations/*.py`, or when the user says "is this migration safe",
  "audit migration", "check migration safety", "will this break prod".
---

# Migration Safety Audit

GrooveShop deploys via an Argo CD PreSync hook (the `prepare-helm` chart in grooveshop-infrastructure) that runs `migrate` **before** the new image rolls. Old pods are still serving traffic when the new schema lands. Destructive migrations break those old pods.

This skill audits the latest migration (or a named one) for that hazard and prescribes the fix.

## Steps

### 1. Identify the migration to audit

If the user named one, use that path. Otherwise find the most recent migration across all apps:

```bash
ls -t src/*/migrations/0*.py 2>/dev/null | head -5
```

### 2. Read the migration file

Read it with the `Read` tool. Look at the `operations = [...]` list.

### 3. Classify each operation

| Operation | Verdict | Reason |
|-----------|---------|--------|
| `AddField` (with `db_default=` or `null=True`) | SAFE | Old code ignores the new column |
| `AddField` (NOT NULL with only `default=`) on an existing table | UNSAFE | Django drops the default right after `ADD COLUMN`; old INSERTs omit the column → IntegrityError |
| `CreateModel` | SAFE | Old code doesn't reference the table |
| `AddIndex` | USUALLY SAFE | A plain build blocks writes on a large table: use `AddIndexAdaptively` with `atomic = False` (`docs/migrations.md`) |
| `AddConstraint` (CHECK, unique; `NOT VALID` too), `AlterUniqueTogether`, `unique=True` on an existing table | UNSAFE without `contract_of` | Old pods may write a row it forbids → IntegrityError. It ships in the release after the one whose writes obey it, with `contract_of` a migration of that one; a unique one on a large table is built with `AddUniqueConstraintAdaptively` |
| `RemoveField` | UNSAFE | Old pods still SELECT/INSERT the column → 500s |
| `DeleteModel` | UNSAFE | Old pods still query the table → 500s |
| `RenameField` | UNSAFE | Both old name (old pods) and new name (new pods) need to exist simultaneously |
| `RenameModel` | UNSAFE | Same reason as RenameField |
| `AlterField` (type widening, e.g. `CharField(50)` → `CharField(100)`) | SAFE | Old code can still read |
| `AlterField` (type narrowing or incompatible change) | UNSAFE | Truncates/breaks old writes |
| `AlterField` (`null=True` → `null=False` without `db_default`) | UNSAFE | Old pods may insert NULL → IntegrityError |
| `AlterField` (`null=False` → `null=True`) | SAFE | More permissive |
| `RunPython` | DEPENDS | Read the callable; classify what it does to data |
| `RunSQL` | DEPENDS | Read the SQL; same logic. A drop / rename / SET NOT NULL needs `contract_of` |
| `SeparateDatabaseAndState` | JUDGE `database_operations` | `state_operations` never touch the database |

Then run the automated gate against a database that is still at the
previous release (not yet migrated). It checks every schema and names
each blocking operation:

```bash
uv run python manage.py migration_preflight
```

### 4. Report findings

For each UNSAFE op, output:
- File and operation (e.g. `src/product/migrations/0042_remove_product_legacy_sku.py: RemoveField`)
- Why it's unsafe (which queries from old code break)
- The two-release split that fixes it

### 5. Prescribe the fix

**Removing a field or model (expand / contract):**
- Release N: the code stops reading and writing it. The migration gives
  the column a `db_default` or `null=True` (the new code stops supplying
  it), then takes the field out of STATE only:
  `SeparateDatabaseAndState(state_operations=[RemoveField(...)], database_operations=[])`.
- Release N+1, once N is what production runs: a `RunSQL` drops the
  column in a migration that declares
  `contract_of = [("<app>", "<release N migration>")]`. `RemoveField`
  cannot — the field already left the state. A deploy that skips N is
  refused by `migration_preflight`.

**Replacing a shape (rename, move, type change):**
- Release N: `AddField` the new field (`null=True` or `db_default=`) and
  copy the old values; the code reads and writes only the new field (no
  dual write, no fallback read), and the old one leaves the state as above.
- Release N+1: a `RunSQL` with `contract_of` re-copies what the old pods
  wrote during N's rollout, then drops the old column. The `amount_due`
  rename in `docs/migrations.md` is the worked example: it re-copies only
  into rows whose new field still holds the default.
- That condition is safe only when the old pods never update a copied value
  and the new code never writes the default over one. Report any other
  column, and one where a stale or default value read during the rollout
  does harm (stock, payment state), as needing a design decision.
- When only the Python name changes, a state-only `RenameField` plus
  `AlterField(db_column=<old column>)` touches no column and is safe in
  one release.

`docs/migrations.md` has the full rule and the worked SEO example.

### 6. Check for long-running operations on hot tables

```bash
grep -l "AddIndex\|AddConstraint" <migration_path>
```

If the table is large (`Order`, `Product`, `OrderItem`), warn: the PreSync Job has `activeDeadlineSeconds=1800` for the whole hook, every schema included — a long `CREATE INDEX` may exceed it, and it blocks writes while it runs. Require `AddIndexAdaptively` with `atomic = False` (`docs/migrations.md`).

### 7. Verify no `--fake` is needed

If the user is renaming an app or moving a model:
```bash
uv run python manage.py migrate --plan | head -20
```
Flag any migrations that would require `--fake` to apply cleanly in a fresh environment.

## Output Format

```text
Migration: <path>
Verdict: SAFE | UNSAFE | NEEDS REVIEW

Findings:
  [UNSAFE] line N: <Operation> — <reason>
    Old-code break: <which queries fail>
    Fix: <two-release split or specific remediation>

  [SAFE]   line M: <Operation> — <why it's fine>

Recommendation:
  <single sentence: ship as-is | split into two releases | rewrite as additive>
```

## Notes

- Never edit the migration file yourself — the user owns the model design decision; this skill only reports.
- The PreSync hook deploy model and the rule are in `docs/migrations.md`.
- If the user explicitly accepts downtime for a release, UNSAFE migrations become acceptable — note that as the user's call; the migration then declares `accepted_downtime = "<reason>"`, which the preflight reports without blocking.
