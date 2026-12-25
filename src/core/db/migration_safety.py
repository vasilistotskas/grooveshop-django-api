"""Classify pending migrations against the release that is still serving.

The Argo CD PreSync hook migrates BEFORE the new image rolls out, so the
previous release keeps querying the new schema until its last pod exits.
``makemigrations --check`` keeps every release's models equal to its
migration state, which makes the state of the migrations a release has
applied to a schema the model state of that release. ``migration_preflight``
works out which applied migrations the releases that may serve have
(``core.db.serving_migrations``) and passes their state here. A pending
operation is therefore unsafe when its DATABASE effect removes, renames
or tightens a (table, column) that exists in that serving state:

* a table or column disappears (``RemoveField``, ``DeleteModel``,
  ``RenameField``, ``RenameModel``, ``AlterModelTable``, an ``AlterField``
  that changes the column name) — the old ORM selects it by name;
* a column that exists becomes NOT NULL with no ``db_default`` — the old
  code may still write NULL;
* a NOT NULL column without ``db_default`` is added to a table that
  exists — Django drops the migration's default right after ``ADD
  COLUMN``, and the old INSERTs do not name the column;
* a constraint (CHECK, unique, exclusion, foreign key) is added to a table
  that exists, by an operation of its own or with a field that carries one —
  the old code may write rows that break it, and ``NOT VALID`` spares only
  the rows already there. No state says what the old code writes, so the
  migration does: ``contract_of`` names a migration of the release that
  already obeys the constraint, and an earlier deploy must have applied it.
  A unique constraint over a new nullable column without a default needs
  none: the old code leaves the column NULL, and NULLs never collide.

Operations on tables the serving state does not have are always safe, so
a fresh schema (``tenant_create``, CI, the test database) passes by
construction. ``SeparateDatabaseAndState`` is judged by its
``database_operations`` only. ``RunSQL`` is opaque: SQL that drops,
renames, sets NOT NULL or constrains a table that exists is allowed only in
a migration that declares ``contract_of``, and only once every migration it
names was applied by an earlier deploy; a table or column it drops or
renames must also be out of the serving state, whatever it declares.
``RunPython`` is not classified.

``accepted_downtime = "<reason>"`` on a migration reports its findings
without blocking. See ``docs/migrations.md``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from django.contrib.postgres.functions import RandomUUID
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.backends.utils import truncate_name
from django.db.migrations import operations
from django.db.migrations.migration import Migration
from django.db.migrations.operations.base import Operation
from django.db.migrations.operations.fields import FieldOperation
from django.db.migrations.operations.models import ModelOperation
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.fields import NOT_PROVIDED
from django.db.models.functions import UUID4, UUID7
from django.db.models.options import normalize_together

from core.db.migration_operations import AddUniqueConstraintAdaptively

type Allow = Callable[..., bool]
"""``allow(app_label, model_name=None, **hints)`` — the router's verdict
for the schema being checked, as ``Operation.allow_migrate_model`` asks
it."""

type Key = tuple[str, str | None]
"""``(table, column)``; ``column`` is ``None`` for the table itself."""

type MigrationKey = tuple[str, str]

_SCHEMA_OPERATIONS = (
    operations.AddField,
    operations.RemoveField,
    operations.AlterField,
    operations.RenameField,
    operations.DeleteModel,
    operations.RenameModel,
    operations.AlterModelTable,
)

# PostgreSQL's ``AddConstraintNotValid`` is an ``AddConstraint``.
_CONSTRAINT_OPERATIONS = (
    operations.AddConstraint,
    AddUniqueConstraintAdaptively,
)

#: Defaults that give each row a value of its own.
_OWN_VALUE_PER_ROW = (RandomUUID, UUID4, UUID7)

_DESTRUCTIVE_SQL = re.compile(
    r"\bDROP\s+TABLE\b"
    r"|\bALTER\s+TABLE\b[^;]*?\b(?:"
    r"RENAME\b(?!\s+CONSTRAINT\b)"
    r"|DROP\s+(?!CONSTRAINT\b|DEFAULT\b|NOT\s+NULL\b|EXPRESSION\b|IDENTITY\b)"
    r"|SET\s+NOT\s+NULL\b"
    r")",
    re.IGNORECASE,
)

_IDENTIFIER = r'(?:"[^"]+"|[A-Za-z_]\w*)'
_TABLE_REF = rf"(?:{_IDENTIFIER}\s*\.\s*)?(?P<table>{_IDENTIFIER})"
_IF_EXISTS = r"(?:IF\s+EXISTS\s+)?"
_ALTER_TABLE = re.compile(
    rf"\bALTER\s+TABLE\s+{_IF_EXISTS}(?:ONLY\s+)?{_TABLE_REF}"
    r"(?P<actions>[^;]*)",
    re.IGNORECASE,
)
_DROP_TABLE = re.compile(
    rf"\bDROP\s+TABLE\s+{_IF_EXISTS}(?P<tables>[^;]*)", re.IGNORECASE
)
_DROP_COLUMN = re.compile(
    r"\bDROP\s+(?!CONSTRAINT\b|DEFAULT\b|NOT\s+NULL\b|EXPRESSION\b"
    rf"|IDENTITY\b)(?:COLUMN\s+)?{_IF_EXISTS}(?P<column>{_IDENTIFIER})",
    re.IGNORECASE,
)
_RENAME = re.compile(
    r"\bRENAME\s+(?!CONSTRAINT\b)(?:(?P<table>TO\b)"
    rf"|(?:COLUMN\s+)?(?P<column>{_IDENTIFIER})\s+TO\b)",
    re.IGNORECASE,
)
# ``ADD NOT NULL column`` is a table constraint since PostgreSQL 18.
_TABLE_CONSTRAINT = (
    r"(?:CONSTRAINT|CHECK|UNIQUE|EXCLUDE|PRIMARY\s+KEY|FOREIGN\s+KEY"
    r"|NOT\s+NULL)\b"
)
_ADD_CONSTRAINT = re.compile(rf"\bADD\s+{_TABLE_CONSTRAINT}", re.IGNORECASE)
# One added column and its definition, up to the statement's next action.
_ADD_COLUMN = re.compile(
    rf"\bADD\s+(?!{_TABLE_CONSTRAINT})(?:COLUMN\s+)?"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?(?P<column>{_IDENTIFIER})\s+"
    r"(?P<definition>(?:(?!,\s*(?:ADD|ALTER|DROP|VALIDATE)\b)[^;])*)",
    re.IGNORECASE,
)
# How Django itself ends an ``AddField`` with a plain ``default``.
_DROP_DEFAULT = re.compile(
    rf"\bALTER\s+(?:COLUMN\s+)?(?P<column>{_IDENTIFIER})\s+DROP\s+DEFAULT\b",
    re.IGNORECASE,
)
_QUOTED_IDENTIFIER = re.compile(r'"(?:[^"]|"")*"')
_FILLS_ITSELF = re.compile(
    r"\b(?:DEFAULT|GENERATED|(?:SMALL|BIG)?SERIAL)\b", re.IGNORECASE
)
_NOT_NULL = re.compile(r"\bNOT\s+NULL\b", re.IGNORECASE)
_HAS_CHECK = re.compile(r"\bCHECK\s*\(", re.IGNORECASE)
_HAS_UNIQUE = re.compile(r"\bUNIQUE\b", re.IGNORECASE)
_HAS_REFERENCE = re.compile(r"\bREFERENCES\b", re.IGNORECASE)
_NULLS_COLLIDE = re.compile(r"\bNULLS\s+NOT\s+DISTINCT\b", re.IGNORECASE)
_CREATE_UNIQUE_INDEX = re.compile(
    r"\bCREATE\s+UNIQUE\s+INDEX\b[^;]*?\bON\s+(?:ONLY\s+)?"
    rf"{_TABLE_REF}",
    re.IGNORECASE,
)

# A quoted identifier is kept, a string constant emptied and a comment made
# the whitespace PostgreSQL reads it as. A dollar-quoted body is kept: a
# ``DO`` block's is SQL that runs.
_QUOTED_OR_COMMENT = re.compile(
    r"""(?P<identifier>"(?:[^"]|"")*")"""
    r"""|(?P<constant>'(?:[^']|'')*')"""
    r"""|--[^\n]*|/\*.*?\*/""",
    re.DOTALL,
)


def _statements(sql: str) -> str:
    """``sql`` with nothing in it that only looks like SQL."""

    def replace(match: re.Match[str]) -> str:
        if match["identifier"]:
            return match["identifier"]
        return "''" if match["constant"] else " "

    return _QUOTED_OR_COMMENT.sub(replace, sql)


def _unquoted(identifier: str) -> str:
    if identifier.startswith('"'):
        return identifier[1:-1]
    return identifier.lower()


@dataclass(frozen=True)
class Finding:
    migration: MigrationKey
    operation: str
    reason: str
    accepted_downtime: str = ""

    @property
    def blocking(self) -> bool:
        return not self.accepted_downtime


def _table(
    app_label: str, model_state: ModelState, max_length: int | None
) -> str:
    # django/db/models/options.py: Options.contribute_to_class
    return model_state.options.get("db_table") or truncate_name(
        f"{app_label}_{model_state.name_lower}", max_length
    )


def _column(name: str, field: models.Field) -> str | None:
    if isinstance(field, models.CompositePrimaryKey):
        return None
    if isinstance(field, models.ForeignObject) and not isinstance(
        field, models.ForeignKey
    ):
        return None
    if field.db_column:
        return field.db_column
    # ForeignKey.get_attname (fields/related.py) needs a bound field.
    return f"{name}_id" if isinstance(field, models.ForeignKey) else name


def _model_keys(
    app_label: str, model_state: ModelState | None, max_length: int | None
) -> dict[Key, models.Field | None]:
    """Every table and column one model owns in the database."""
    if model_state is None:
        return {}
    options = model_state.options
    if not options.get("managed", True) or options.get("proxy"):
        return {}
    table = _table(app_label, model_state, max_length)
    keys: dict[Key, models.Field | None] = {(table, None): None}
    for name, field in model_state.fields.items():
        if isinstance(field, models.ManyToManyField):
            # Only an auto-created join table belongs to this model; an
            # explicit ``through`` model is a model of its own.
            if field.remote_field.through is None:
                # fields/related.py: ManyToManyField._get_m2m_db_table
                join = field.db_table or truncate_name(
                    f"{table}_{name}", max_length
                )
                keys[(join, None)] = field
            continue
        column = _column(name, field)
        if column:
            keys[(table, column)] = field
    return keys


def schema_keys(
    state: ProjectState, allow: Allow, max_length: int | None
) -> frozenset[Key]:
    """The tables and columns the serving release can read."""
    keys: set[Key] = set()
    for (app_label, model_name), model_state in state.models.items():
        if allow(app_label, model_name=model_name):
            keys.update(_model_keys(app_label, model_state, max_length))
    return frozenset(keys)


def _touched_models(operation: Operation) -> tuple[str, ...]:
    if isinstance(operation, FieldOperation):
        return (operation.model_name_lower,)
    if isinstance(operation, operations.RenameModel):
        return (operation.old_name_lower, operation.new_name_lower)
    assert isinstance(operation, ModelOperation)  # _SCHEMA_OPERATIONS
    return (operation.name_lower,)


def _describe(key: Key) -> str:
    table, column = key
    return f"table {table}" if column is None else f"column {table}.{column}"


def _needs_a_value(field: models.Field | None) -> bool:
    return (
        field is not None
        and not field.many_to_many
        and not field.null
        and field.db_default is NOT_PROVIDED
        and not field.primary_key
        and not isinstance(field, models.GeneratedField)
    )


def _schema_operation(
    operation: Operation,
    app_label: str,
    state: ProjectState,
    serving: frozenset[Key],
    allow: Allow,
    max_length: int | None,
) -> list[str]:
    """Apply ``operation`` to ``state``; return why it is unsafe, if it is."""
    names = [
        name
        for name in _touched_models(operation)
        if allow(app_label, model_name=name)
    ]
    before: dict[Key, models.Field | None] = {}
    for name in names:
        before.update(
            _model_keys(
                app_label, state.models.get((app_label, name)), max_length
            )
        )
    operation.state_forwards(app_label, state)
    after: dict[Key, models.Field | None] = {}
    for name in names:
        after.update(
            _model_keys(
                app_label, state.models.get((app_label, name)), max_length
            )
        )

    reasons = []
    gone = {key for key in before.keys() - after.keys() if key in serving}
    gone_tables = {table for table, column in gone if column is None}
    for key in sorted(gone, key=str):
        if key[1] is not None and key[0] in gone_tables:
            continue
        reasons.append(
            f"removes {_describe(key)}, which the serving release still reads"
        )
    for key in sorted(before.keys() & after.keys(), key=str):
        old, new = before[key], after[key]
        if (
            key in serving
            and old is not None
            and old.null
            and _needs_a_value(new)
        ):
            reasons.append(
                f"makes {_describe(key)} NOT NULL without db_default; the "
                "serving release may still write NULL"
            )
        elif (
            key not in serving
            and (key[0], None) in serving
            and old is not None
            and not _needs_a_value(old)
            and _needs_a_value(new)
        ):
            # New in this deploy, and harmless until now.
            reasons.append(
                f"leaves NOT NULL {_describe(key)} without db_default; "
                "the serving release's INSERTs do not name it"
            )
    if not isinstance(operation, operations.AddField):
        return reasons  # a rename's new name is not a new column
    for key in sorted(after.keys() - before.keys(), key=str):
        if (key[0], None) in serving and _needs_a_value(after[key]):
            reasons.append(
                f"adds NOT NULL {_describe(key)} without db_default; "
                "the serving release's INSERTs do not name it"
            )
    return reasons


def _contract_reasons(
    migration: Migration, walk: _Walk, *, undeclared: list[str]
) -> list[str]:
    """Why ``migration`` may not finish what an earlier release started:
    ``undeclared`` when it names no migration of that release, else each
    migration it names that no earlier deploy applied."""
    contract_of: Sequence[MigrationKey] = getattr(migration, "contract_of", ())
    if not contract_of:
        return undeclared
    reasons = []
    for app, name in contract_of:
        target = (app, name)
        if target in walk.pending:
            reasons.append(
                f"contract_of {app}.{name} is pending in this "
                "same deploy; deploy the release that contains it first"
            )
        elif target not in walk.applied:
            reasons.append(
                f"contract_of {app}.{name} is not an applied "
                "migration of this schema"
            )
    return reasons


def _check_of(field: models.Field) -> str | None:
    """The CHECK PostgreSQL gets with the field's column. ``db_check`` needs
    a bound field to name the column; the one it would fill in is enough to
    tell a field that has one from a field that has none."""
    return DatabaseWrapper.data_type_check_constraints.get(
        field.get_internal_type()
    )


def _references(field: models.Field) -> str | None:
    """The model the database holds the field's values to."""
    if isinstance(field, models.ForeignKey) and field.db_constraint:
        return str(field.remote_field.model).lower()
    return None


def _fills_itself(field: models.Field) -> bool:
    """Whether PostgreSQL gives a row that does not name the field's column
    a value, so that it is not NULL."""
    if isinstance(field, models.GeneratedField):
        return True
    default = field.db_default
    if isinstance(default, models.Value):
        default = default.value
    return default is not NOT_PROVIDED and default is not None


def _fills_alike(field: models.Field) -> bool:
    """Whether two rows that do not name the field's column can get the same
    value: any default but a function known to give each row its own."""
    return _fills_itself(field) and not isinstance(
        field.db_default, _OWN_VALUE_PER_ROW
    )


def _left_null(
    names: Iterable[str],
    table: str,
    fields: dict[str, models.Field],
    walk: _Walk,
) -> bool:
    """Whether the serving release leaves one of the columns NULL in every
    row it writes: it is new, nullable and has no default."""
    for name in names:
        field = fields.get(name)
        if (
            field is not None
            and field.null
            and not _fills_itself(field)
            and (table, _column(name, field)) not in walk.serving
        ):
            return True
    return False


def _unique_sets(model_state: ModelState) -> dict[str, tuple[str, ...]]:
    """What the model keeps unique over several fields or under a condition,
    where NULLs do not collide: the constraint's name to its fields."""
    sets = {
        constraint.name: tuple(constraint.fields)
        for constraint in model_state.options.get("constraints", ())
        if isinstance(constraint, models.UniqueConstraint)
        and constraint.fields
        and constraint.nulls_distinct is not False
    }
    together = normalize_together(
        model_state.options.get("unique_together", ())
    )
    return sets | {
        f"unique ({', '.join(fields)})": tuple(fields) for fields in together
    }


def _constraints_of(
    operation: Operation, held: ModelState, table: str, walk: _Walk
) -> list[str]:
    """The constraints ``operation`` adds that a row of the serving release
    can break. ``held`` is the model before the operation."""
    if isinstance(operation, _CONSTRAINT_OPERATIONS):
        constraint = operation.constraint
        if (
            isinstance(constraint, models.UniqueConstraint)
            and constraint.nulls_distinct is not False
            and _left_null(constraint.fields, table, held.fields, walk)
        ):
            return []
        return [constraint.name]
    if isinstance(operation, operations.AlterUniqueTogether):
        return [
            f"unique ({', '.join(fields)})"
            for fields in sorted(
                (operation.option_value or set())
                - set(
                    normalize_together(held.options.get("unique_together", ()))
                )
            )
            if not _left_null(fields, table, held.fields, walk)
        ]
    if isinstance(operation, operations.AddField):
        # The serving release does not name the column, so its rows all take
        # the default: one value for all of them is a duplicate.
        field = operation.field
        if not field.many_to_many and field.unique and _fills_alike(field):
            return [f"unique ({operation.name})"]
        return []
    if isinstance(operation, operations.AlterField):
        old, new = held.fields[operation.name], operation.field
        # A column new in this deploy takes the default in the serving
        # release's rows, or stays NULL.
        named = (table, _column(operation.name, old)) in walk.serving
        added = []
        if new.unique and (
            not old.unique
            if named
            else _fills_alike(new) and not (old.unique and _fills_alike(old))
        ):
            added.append(f"unique ({operation.name})")
        check, target = _check_of(new), _references(new)
        if named and check and check != _check_of(old):
            added.append(f"check ({operation.name})")
        if named and target and target != _references(old):
            added.append(f"foreign key ({operation.name})")
        # A unique constraint that was safe because the column stayed NULL.
        fields = held.fields | {operation.name: new}
        added += [
            name
            for name, covered in sorted(_unique_sets(held).items())
            if _fills_itself(new)
            and _left_null(covered, table, held.fields, walk)
            and not _left_null(covered, table, fields, walk)
        ]
        return added
    return []


def _new_constraints(
    operation: Operation, app_label: str, state: ProjectState, walk: _Walk
) -> list[str]:
    """The constraints ``operation`` adds to a table the serving release
    writes, and that a row of it can break. ``state`` is the state before the
    operation."""
    if isinstance(operation, _CONSTRAINT_OPERATIONS):
        model_name = operation.model_name.lower()
    elif isinstance(operation, operations.AlterUniqueTogether):
        model_name = operation.name_lower
    elif isinstance(operation, operations.AddField | operations.AlterField):
        model_name = operation.model_name_lower
    else:
        return []
    if not walk.allow(app_label, model_name=model_name):
        return []
    held = state.models[app_label, model_name]
    table = _table(app_label, held, walk.max_length)
    if (table, None) not in walk.serving:
        return []
    return [
        f"constraint {constraint} to {table}"
        for constraint in _constraints_of(operation, held, table, walk)
    ]


def _constraint_reasons(
    operation: Operation, migration: Migration, state: ProjectState, walk: _Walk
) -> list[str]:
    added = _new_constraints(operation, migration.app_label, state, walk)
    if not added:
        return []
    return _contract_reasons(
        migration,
        walk,
        undeclared=[
            f"adds {constraint}, which the serving release's writes may "
            "break; declare contract_of naming a migration of the release "
            "that already obeys it"
            for constraint in added
        ],
    )


def _sql_text(sql: str | Iterable) -> str:
    """``RunSQL.sql``: a string, or a list of strings / (sql, params)."""
    if isinstance(sql, str):
        return sql
    return ";\n".join(
        str(item[0] if isinstance(item, list | tuple) else item) for item in sql
    )


def _removed_keys(sql: str) -> set[Key]:
    """The tables and columns ``sql`` drops or renames."""
    removed: set[Key] = set()
    for statement in _ALTER_TABLE.finditer(sql):
        table = _unquoted(statement["table"])
        actions = statement["actions"]
        for drop in _DROP_COLUMN.finditer(actions):
            removed.add((table, _unquoted(drop["column"])))
        for rename in _RENAME.finditer(actions):
            column = rename["column"]
            removed.add((table, _unquoted(column) if column else None))
    for statement in _DROP_TABLE.finditer(sql):
        for name in statement["tables"].split(","):
            if named := re.match(rf"\s*{_TABLE_REF}", name):
                removed.add((_unquoted(named["table"]), None))
    return removed


def _is_constrained_column(definition: str, *, loses_default: bool) -> bool:
    """Whether a row that does not name an added column can break what its
    *definition* asks: a CHECK (it may read another column), NOT NULL with
    nothing to fill it, or a default that can repeat (UNIQUE) or name no row
    (REFERENCES)."""
    words = _QUOTED_IDENTIFIER.sub("x", definition)
    if _HAS_CHECK.search(words):
        return True
    fills_itself = _FILLS_ITSELF.search(words) is not None and not loses_default
    if fills_itself:
        return bool(_HAS_UNIQUE.search(words) or _HAS_REFERENCE.search(words))
    return bool(_NOT_NULL.search(words) or _NULLS_COLLIDE.search(words))


def _constrained_tables(sql: str) -> set[str]:
    """The tables ``sql`` adds a constraint or a unique index to."""
    statements = [
        (_unquoted(statement["table"]), statement["actions"])
        for statement in _ALTER_TABLE.finditer(sql)
    ]
    without_default = {
        (table, _unquoted(column["column"]))
        for table, actions in statements
        for column in _DROP_DEFAULT.finditer(actions)
    }
    tables = {
        table
        for table, actions in statements
        if _ADD_CONSTRAINT.search(actions)
        or any(
            _is_constrained_column(
                column["definition"],
                loses_default=(table, _unquoted(column["column"]))
                in without_default,
            )
            for column in _ADD_COLUMN.finditer(actions)
        )
    }
    return tables | {
        _unquoted(statement["table"])
        for statement in _CREATE_UNIQUE_INDEX.finditer(sql)
    }


def _run_sql(
    operation: operations.RunSQL, migration: Migration, walk: _Walk
) -> list[str]:
    if not walk.allow(migration.app_label, **operation.hints):
        return []
    sql = _statements(_sql_text(operation.sql))
    undeclared = []
    # Without an applied migration of the app the schema is fresh: nothing
    # serves it yet.
    if _DESTRUCTIVE_SQL.search(sql) and any(
        app == migration.app_label for app, _ in walk.applied
    ):
        undeclared.append(
            "RunSQL drops, renames or sets NOT NULL; declare contract_of "
            "naming the migration that took the columns out of state"
        )
    undeclared += [
        f"RunSQL adds a constraint to {table}, which the serving release's "
        "writes may break; declare contract_of naming a migration of the "
        "release that already obeys it"
        for table in sorted(_constrained_tables(sql))
        if (table, None) in walk.serving
    ]
    if not undeclared:
        return []
    if reasons := _contract_reasons(migration, walk, undeclared=undeclared):
        return reasons
    # ``contract_of`` says which migration took a column out of state; this
    # says whether it did. ``shipping`` 0025 kept ``country`` in the state
    # for a dual write, and a drop naming it would have passed.
    return [
        f"removes {_describe(key)}, which the serving release still reads"
        for key in sorted(_removed_keys(sql) & walk.serving, key=str)
    ]


@dataclass(frozen=True)
class _Walk:
    serving: frozenset[Key]
    allow: Allow
    applied: frozenset[MigrationKey]
    pending: frozenset[MigrationKey]
    max_length: int | None


def _operation_reasons(
    operation: Operation,
    migration: Migration,
    state: ProjectState,
    walk: _Walk,
) -> list[str]:
    """Apply ``operation`` to ``state``; return why it is unsafe."""
    app_label = migration.app_label
    if isinstance(operation, operations.SeparateDatabaseAndState):
        # special.py: database_forwards walks database_operations on a
        # clone of the state; only the state_operations move the state.
        database_state = state.clone()
        reasons = []
        for database_operation in operation.database_operations:
            reasons += _operation_reasons(
                database_operation, migration, database_state, walk
            )
        operation.state_forwards(app_label, state)
        return reasons
    reasons = _constraint_reasons(operation, migration, state, walk)
    if isinstance(operation, _SCHEMA_OPERATIONS):
        return reasons + _schema_operation(
            operation,
            app_label,
            state,
            walk.serving,
            walk.allow,
            walk.max_length,
        )
    if isinstance(operation, operations.RunSQL):
        reasons = _run_sql(operation, migration, walk)
    operation.state_forwards(app_label, state)
    return reasons


def classify(
    plan: Iterable[Migration],
    state: ProjectState,
    *,
    allow: Allow,
    applied: frozenset[MigrationKey],
    max_length: int | None,
) -> list[Finding]:
    """Findings for ``plan`` (forwards, in order) on top of ``state``.

    ``state`` is the state of the serving release's migrations — its
    models. It is left untouched; the walk runs on a clone.
    """
    plan = list(plan)
    state = state.clone()
    walk = _Walk(
        serving=schema_keys(state, allow, max_length),
        allow=allow,
        applied=applied,
        pending=frozenset((m.app_label, m.name) for m in plan),
        max_length=max_length,
    )
    findings = []
    for migration in plan:
        accepted = getattr(migration, "accepted_downtime", "")
        for operation in migration.operations:
            description = operation.describe()
            for reason in _operation_reasons(operation, migration, state, walk):
                findings.append(
                    Finding(
                        (migration.app_label, migration.name),
                        description,
                        reason,
                        accepted,
                    )
                )
    return findings
