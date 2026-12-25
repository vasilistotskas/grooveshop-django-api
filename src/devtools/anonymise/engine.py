"""Anonymise a restored production database, in place, for staging.

``anonymise_database()`` runs over the public schema and every tenant
schema inside ONE transaction:

1. read every schema once, before anything changes: the identities that
   must keep working (platform staff, each store's shared demo logins),
   every original the run will replace, and every value staging keeps on
   purpose (``exemptions.NOT_PERSONAL_FIELDS``,
   ``exemptions.STORE_IDENTITY_SETTINGS``, what ``rules.Scrub`` keeps of those
   accounts);
2. apply every ``Scrub`` and ``Delete`` of ``rules.REGISTRY`` to the
   schemas its model lives in, replacing every original wherever a rule
   covers it, one that is also kept somewhere included;
3. read the whole database back for any original value that survived
   (``scan.py``) and roll everything back if one did. Only here is a kept
   value no leak: a column no rule covers may hold it.

Only ``QuerySet.update``, ``bulk_update`` and ``delete`` are used, never
``save()``: no signal fires, so nothing is indexed, mailed, queued or
cache-invalidated by the rewrite, and ``updated_at`` keeps its value.

The command refuses anywhere but ``SYSTEM_ENV=staging`` (and this module
does again, so a caller cannot skip the command's check).
"""

from __future__ import annotations

import copy
import logging
import os
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from django.apps import apps
from django.db import connection, transaction
from django.db.models import Field, Model, ProtectedError, Q
from django_tenants.utils import get_public_schema_name, schema_context
from extra_settings.models import Setting

from core.utils.json_paths import JsonPath, drop_paths
from core.utils.redaction import redact, redaction_texts
from devtools.anonymise import (
    credentials,
    exemptions,
    fakes,
    redaction,
    rules,
    scan,
)
from devtools.anonymise.guard import require_staging
from devtools.anonymise.rules import F, Kind
from order.models import Order
from order.models.withdrawal import OrderWithdrawal
from tenant.app_labels import shared_only_app_labels, tenant_only_app_labels
from tenant.models import Tenant, UserTenantMembership
from user.models import UserAccount

logger = logging.getLogger(__name__)

_BATCH = 1000
# Schemas Postgres or the operator own; not store data.
_SYSTEM_SCHEMAS = frozenset(
    {"information_schema", "metric_helpers", "user_management"}
)
_DEMO_SETTINGS = (
    "DEMO_ACCOUNT_ENABLED",
    "DEMO_ACCOUNT_EMAIL",
    "DEMO_ACCOUNT_B2B_EMAIL",
)


class ResidueFound(RuntimeError):
    """An original value survived the rewrite."""


class UnknownSchema(RuntimeError):
    """The database holds a schema no tenant row accounts for."""


@dataclass
class Report:
    scrubbed: Counter[str] = field(default_factory=Counter)
    deleted: Counter[str] = field(default_factory=Counter)
    cleared: Counter[str] = field(default_factory=Counter)
    switched_off: Counter[str] = field(default_factory=Counter)
    kept_users: dict[str, int] = field(default_factory=dict)

    def lines(self) -> Iterator[str]:
        for label, count in sorted(self.scrubbed.items()):
            yield f"scrubbed {count:>7}  {label}"
        for label, count in sorted(self.cleared.items()):
            yield f"cleared  {count:>7}  {label} credentials"
        for label, count in sorted(self.deleted.items()):
            yield f"deleted  {count:>7}  {label}"
        for schema, count in sorted(self.switched_off.items()):
            yield f"off      {count:>7}  outbound settings in {schema}"
        for schema, count in sorted(self.kept_users.items()):
            yield f"kept     {count:>7}  accounts in {schema}"


@dataclass
class Subject:
    """Whose data a row is, resolved to a fake person and place."""

    person: fakes.Person
    place: fakes.Place


@dataclass
class _Context:
    """Per-run state shared by every schema."""

    # Every original the run replaces: what the rewrite looks for.
    canaries: scan.Canaries = field(default_factory=scan.Canaries)
    # Values that may stand in the result, the fakes and what is kept: the
    # scan does not look for them, the rewrite still does.
    present: set[str] = field(default_factory=set)
    report: Report = field(default_factory=Report)


@dataclass
class _Schema:
    """Per-schema state, read BEFORE any row of it is rewritten."""

    name: str
    public: bool
    kept: frozenset[int]
    user_emails: dict[int, str]
    order_users: dict[int, int | None]
    # What a customer typed as a reason, by order: free text that no shape
    # marks, copied into the order's other records.
    order_texts: dict[int, list[str]]


def _present(value: Any) -> bool:
    """Is there anything to replace? ``None`` and empty containers: no."""
    if value is None:
        return False
    if isinstance(value, str | bytes | list | tuple | dict):
        return bool(value)
    return True


def _in_schema(model: type[Model], schema: str, public: str) -> bool:
    app = model._meta.app_label
    if schema == public:
        return app not in tenant_only_app_labels()
    return app not in shared_only_app_labels()


def _demo_emails() -> set[str]:
    """The shared demo logins of the CURRENT schema, read from the table.

    Not through ``Setting.get``: that reads a cache keyed by schema, which
    on staging holds the previous database's values.
    """
    values = {
        s.name: s.value
        for s in Setting._base_manager.filter(name__in=_DEMO_SETTINGS)
    }
    if not values.get("DEMO_ACCOUNT_ENABLED"):
        return set()
    return {
        str(values[name]).strip().casefold()
        for name in ("DEMO_ACCOUNT_EMAIL", "DEMO_ACCOUNT_B2B_EMAIL")
        if values.get(name)
    }


def _kept_user_ids(schema: str, public: str) -> frozenset[int]:
    """Accounts that must keep signing in; ``_kept_fields`` says with what.

    In the public schema ``user_useraccount`` IS the platform table:
    staff, superusers and anyone with a tenant membership are operator
    logins (``tenant.membership.is_platform_identity``). In a store's
    schema every account is a customer, bar the shared demo logins the
    storefront prints a sign-in button for.
    """
    users = UserAccount._base_manager
    if schema == public:
        members = UserTenantMembership.objects.values("user_id")
        query = Q(is_staff=True) | Q(is_superuser=True) | Q(pk__in=members)
        return frozenset(users.filter(query).values_list("pk", flat=True))
    emails = _demo_emails()
    if not emails:
        return frozenset()
    return frozenset(
        pk
        for pk, email in users.values_list("pk", "email")
        if email and email.casefold() in emails
    )


def _order_texts() -> dict[int, list[str]]:
    """The cancel and withdrawal reasons customers typed, by order.

    Erasure finds their copies the same way (``order.privacy``): the refund,
    the ledger row, the stock log and the history repeat a reason after words
    of their own ("Order 5 canceled: ...").
    """
    typed: dict[int, list[object]] = {}
    for rows in (
        Order._base_manager.values_list("pk", "metadata__cancellation__reason"),
        OrderWithdrawal._base_manager.values_list("order_id", "reason"),
    ):
        for order_id, reason in rows:
            if isinstance(reason, str):
                typed.setdefault(order_id, []).append(reason)
    return {
        order_id: texts
        for order_id, raw in typed.items()
        if (texts := redaction_texts(*raw))
    }


def _read_schema(name: str, public: str) -> _Schema:
    order_users: dict[int, int | None] = {}
    order_texts: dict[int, list[str]] = {}
    if name != public:
        order_users = dict(Order._base_manager.values_list("pk", "user_id"))
        order_texts = _order_texts()
    return _Schema(
        name=name,
        public=name == public,
        kept=_kept_user_ids(name, public),
        user_emails={
            pk: email.casefold()
            for pk, email in UserAccount._base_manager.values_list(
                "pk", "email"
            )
            if email
        },
        order_users=order_users,
        order_texts=order_texts,
    )


def _subject(
    rule: rules.Scrub, row: dict[str, Any], label: str, schema: _Schema
) -> tuple[Subject, Subject]:
    """``(linked, own)`` subjects of ``row``.

    ``linked`` follows the row's account or order, so every row of one
    customer resolves one fake person; ``own`` is keyed by the row alone,
    for the fields that belong to someone else (a gift card's sender).
    """
    own_key = f"{label}:{row['pk']}"
    own = Subject(fakes.person(own_key), fakes.place(own_key))
    person_key = place_key = own_key
    if rule.order_fk:
        if order_id := row[f"{rule.order_fk}_id"]:
            user_id = schema.order_users.get(order_id)
            place_key = f"order.Order:{order_id}"
            person_key = f"user:{user_id}" if user_id else place_key
    elif user_id := _account_id(rule, row):
        person_key = f"user:{user_id}"
    return Subject(fakes.person(person_key), fakes.place(place_key)), own


def _account_id(rule: rules.Scrub, row: dict[str, Any]) -> int | None:
    """The account ``row`` is, or belongs to."""
    if rule.is_user:
        return row["pk"]
    return row[f"{rule.user_fk}_id"] if rule.user_fk else None


def _kept_fields(
    rule: rules.Scrub, row: dict[str, Any], schema: _Schema
) -> frozenset[str]:
    """The fields of ``row`` that stay, because a kept account signs in with
    them. Only what the rule names: an order placed with a shared demo login
    is a real visitor's, and so is a name typed into its profile."""
    if _account_id(rule, row) not in schema.kept:
        return frozenset()
    if schema.public:
        return frozenset(rule.fields) if rule.kept_for_operator else frozenset()
    return frozenset(
        name
        for name in rule.kept_for_demo
        # Of the login's addresses, the published one alone.
        if _kind(rule.fields[name]) is not Kind.ALT_EMAIL
        or _is_primary_email(row, row[name], schema)
    )


def _fake(
    kind: Kind, original: Any, row_key: str, subject: Subject, name: str
) -> Any:
    person, place = subject.person, subject.place
    match kind:
        case Kind.EMAIL | Kind.ALT_EMAIL:
            return person.email
        case Kind.FIRST_NAME:
            return person.first_name
        case Kind.LAST_NAME:
            return person.last_name
        case Kind.FULL_NAME:
            return person.full_name
        case Kind.USERNAME:
            return person.username
        case Kind.PHONE:
            return person.phone
        case Kind.STREET:
            return place.street
        case Kind.STREET_NUMBER:
            return place.street_number
        case Kind.STREET_LINE:
            return f"{place.street} {place.street_number}"
        case Kind.CITY:
            return place.city
        case Kind.ZIPCODE:
            return place.zipcode
        case Kind.PLACE:
            return place.place
        case Kind.COMPANY:
            return place.company
        case Kind.VAT_ID:
            return place.vat_id
        case Kind.TAX_OFFICE:
            return place.tax_office
        case Kind.ACTIVITY:
            return place.activity
        case Kind.FREE_TEXT:
            return fakes.sentence(f"{row_key}.{name}")
        case Kind.BLANK:
            return ""
        case Kind.NULL:
            return None
        case Kind.IP:
            return fakes.FAKE_IP
        case Kind.TOKEN:
            return fakes.token(f"{row_key}.{name}")
        case Kind.PASSWORD:
            return "!"
        case Kind.FILENAME:
            _stem, ext = os.path.splitext(str(original))
            return f"attachment-{fakes.token(row_key)[-12:]}{ext}"
        case Kind.UUID:
            return fakes.remap_uuid(original)
        case Kind.CODE:
            return fakes.remap_code(original)
        case Kind.URL:
            return fakes.url(f"{row_key}.{name}")
    raise AssertionError(f"unhandled kind {kind}")


#: Kinds that rewrite what a value contains; every other one replaces it.
_REWRITTEN_KINDS = frozenset({Kind.TEXT, Kind.JSON, Kind.REFERENCE})


def _kind(spec: Kind | F) -> Kind:
    return spec.kind if isinstance(spec, F) else spec


def _known(
    values: dict[str, Any],
    new_values: dict[str, Any],
    rule: rules.Scrub,
) -> list[tuple[str, str]]:
    """``(original, fake)`` for the row's own identity fields."""
    pairs: list[tuple[str, str]] = []
    for name, spec in rule.fields.items():
        kind = _kind(spec)
        if kind in (Kind.EMAIL, Kind.PHONE, Kind.FULL_NAME) and _present(
            values[name]
        ):
            pairs.append((str(values[name]), str(new_values[name])))
    return pairs


def _collect(
    canaries: scan.Canaries,
    rule: rules.Scrub,
    values: dict[str, Any],
    kept: frozenset[str],
) -> None:
    """Remember the originals the row loses: all but its ``kept`` fields."""
    first = last = ""
    for name, spec in rule.fields.items():
        kind = _kind(spec)
        original = values[name]
        if name in kept or not _present(original):
            continue
        match kind:
            case Kind.EMAIL | Kind.ALT_EMAIL:
                canaries.add_email(str(original))
            case Kind.PHONE:
                canaries.add_phone(str(original))
            case Kind.IP:
                canaries.add_ip(str(original))
            case Kind.UUID | Kind.CODE:
                canaries.add_token(str(original))
            case Kind.FULL_NAME:
                canaries.add_name(*str(original).split())
            case Kind.FIRST_NAME:
                first = str(original)
            case Kind.LAST_NAME:
                last = str(original)
    if first and last:
        canaries.add_name(first, last)


def _identity_strings(rule: rules.Scrub, values: dict[str, Any]) -> set[str]:
    """The row's whole-value fields as text, its two name columns joined.

    Not free text: an operator's bio may name anyone, and naming someone
    there must not hide them from the scan.
    """
    by_kind: dict[Kind, str] = {}
    found: set[str] = set()
    for name, spec in rule.fields.items():
        kind = _kind(spec)
        if kind in _REWRITTEN_KINDS or kind is Kind.FREE_TEXT:
            continue
        if _present(values[name]):
            by_kind[kind] = str(values[name])
            found.add(by_kind[kind])
    if Kind.FIRST_NAME in by_kind and Kind.LAST_NAME in by_kind:
        found.add(f"{by_kind[Kind.FIRST_NAME]} {by_kind[Kind.LAST_NAME]}")
    return found


def _fake_strings(subject: Subject) -> set[str]:
    """Every fake a JSON key or a text of ``subject``'s row can be given."""
    person, place = subject.person, subject.place
    return {
        person.full_name,
        person.email,
        person.phone,
        place.company,
        f"{place.street} {place.street_number}",
        place.city,
    }


def _rows(model: type[Model], rule: rules.Scrub) -> Iterator[dict[str, Any]]:
    attnames = [
        f"{fk}_id" for fk in (rule.user_fk, rule.order_fk) if fk is not None
    ]
    queryset = model._base_manager.order_by("pk")
    if rule.where is not None:
        queryset = queryset.filter(rule.where)
    return queryset.values("pk", *attnames, *rule.fields).iterator(
        chunk_size=_BATCH
    )


def _replaced(
    rule: rules.Scrub,
    row: dict[str, Any],
    label: str,
    schema: _Schema,
    subjects: tuple[Subject, Subject],
    kept: frozenset[str],
) -> dict[str, Any]:
    """The row's fields with every whole-value one faked but the ``kept``."""
    linked, own = subjects
    row_key = f"{label}:{row['pk']}"
    new_values = {name: row[name] for name in rule.fields}
    for name, spec in rule.fields.items():
        kind = _kind(spec)
        if name in kept or kind in _REWRITTEN_KINDS or not _present(row[name]):
            continue
        subject = own if isinstance(spec, F) and spec.own else linked
        if kind is Kind.ALT_EMAIL and not _is_primary_email(
            row, row[name], schema
        ):
            subject = own
        new_values[name] = _fake(kind, row[name], row_key, subject, name)
    return new_values


def _learn_rows(
    model: type[Model],
    rule: rules.Scrub,
    schema: _Schema,
    context: _Context,
) -> None:
    """Remember what the rewrite of ``model`` will replace, emit and keep."""
    label = model._meta.label
    for row in _rows(model, rule):
        subjects = _subject(rule, row, label, schema)
        values = {name: row[name] for name in rule.fields}
        kept = _kept_fields(rule, row, schema)
        new_values = _replaced(rule, row, label, schema, subjects, kept)
        if len(kept) < len(rule.fields):
            context.present |= _fake_strings(subjects[0])
        context.present |= _identity_strings(rule, new_values)
        if new_values != values:
            _collect(context.canaries, rule, values, kept)


def _kept_column_values(schema: str, public: str) -> set[str]:
    """What the columns declared kept hold in the CURRENT schema."""
    found: set[str] = set()
    for label in exemptions.NOT_PERSONAL_FIELDS:
        model_label, column = label.rsplit(".", 1)
        model = apps.get_model(model_label)
        if _in_schema(model, schema, public):
            values = model._base_manager.values_list(column, flat=True)
            found.update(str(v) for v in values.distinct() if _present(v))
    if _in_schema(Setting, schema, public):
        settings = Setting._base_manager.filter(
            name__in=exemptions.STORE_IDENTITY_SETTINGS
        )
        found.update(str(s.value) for s in settings if _present(s.value))
    return found


def _dropped_paths(model: type[Model], spec: Kind | F) -> tuple[JsonPath, ...]:
    """The paths a ``JSON`` field loses before the rest is rewritten."""
    if not isinstance(spec, F):
        return ()
    if spec.drop_personal:
        # A model without the attribute fails the run: never skipped.
        return (*spec.drop, *vars(model)["PERSONAL_METADATA"])
    return spec.drop


def _typed_texts(
    model: type[Model],
    rule: rules.Scrub,
    row: dict[str, Any],
    schema: _Schema,
) -> list[str]:
    """What the customer of the row's order typed, to be cut from the row."""
    if rule.order_fk:
        return schema.order_texts.get(row[f"{rule.order_fk}_id"], [])
    return schema.order_texts.get(row["pk"], []) if model is Order else []


def _fit(model: type[Model], name: str, text: str) -> str:
    """``text`` cut to its column: a fake can be longer than the original."""
    column = model._meta.get_field(name)
    assert isinstance(column, Field)
    return text[: column.max_length]


def _scrub_rows(
    model: type[Model],
    rule: rules.Scrub,
    schema: _Schema,
    context: _Context,
) -> int:
    label = model._meta.label
    names = list(rule.fields)
    originals = context.canaries
    changed = 0
    batch: list[Model] = []

    def flush() -> None:
        if batch:
            model._base_manager.bulk_update(batch, names, batch_size=_BATCH)
            batch.clear()

    for row in _rows(model, rule):
        subjects = _subject(rule, row, label, schema)
        linked = subjects[0]
        values = {name: row[name] for name in names}
        kept = _kept_fields(rule, row, schema)
        new_values = _replaced(rule, row, label, schema, subjects, kept)
        known = _known(values, new_values, rule)
        typed = _typed_texts(model, rule, row, schema)
        for name, spec in rule.fields.items():
            kind = _kind(spec)
            if (
                name in kept
                or kind not in _REWRITTEN_KINDS
                or not _present(values[name])
            ):
                continue
            if kind is Kind.TEXT:
                text = redaction.redact_text(
                    redact(str(values[name]), typed), linked, originals, known
                )
                new_values[name] = _fit(model, name, text)
            elif kind is Kind.REFERENCE:
                text = redaction.redact_bearers(str(values[name]), originals)
                new_values[name] = _fit(model, name, text)
            else:
                document = values[name]
                if dropped := _dropped_paths(model, spec):
                    document = copy.deepcopy(document)
                    drop_paths(document, dropped)
                new_values[name] = redaction.redact_json(
                    redact(document, typed), linked, originals, known
                )
        if new_values == values:
            continue
        batch.append(model(pk=row["pk"], **new_values))
        changed += 1
        if len(batch) >= _BATCH:
            flush()
    flush()
    return changed


def _is_primary_email(row: dict[str, Any], email: str, schema: _Schema) -> bool:
    """Is this allauth address the one its account row carries?"""
    owner = schema.user_emails.get(row["user_id"])
    return owner is not None and str(email).casefold() == owner


def _clear_credentials(
    model: type[Model], rule: rules.Scrub, schema: _Schema, context: _Context
) -> None:
    """Set the rule's credential columns to their cleared value.

    One ``UPDATE``; nothing is read back, so a token that no configured
    key opens is cleared rather than raising ``DecryptionError``.
    """
    if rule.clear is None:
        return
    cleared = model._base_manager.update(**rule.clear())
    if cleared:
        label = model._meta.label
        context.report.cleared[f"{schema.name}: {label}"] += cleared


def _assert_credentials_blank(
    models_here: list[type[Model]], name: str
) -> None:
    """No encrypted column of any model in ``name`` holds a value.

    Derived from the field class, not from the rules: a model that gains
    an ``EncryptedCharField`` and no ``clear`` fails the run here, however
    the rules were written.
    """
    left = []
    for model in models_here:
        for column in credentials.encrypted_fields(model):
            if model._base_manager.exclude(**{column.name: ""}).exists():
                left.append(f"{name}.{model._meta.label}.{column.name}")
    if left:
        raise ResidueFound(
            "encrypted credentials survive in: " + ", ".join(sorted(left))
        )


def _delete_all(
    models: list[type[Model]], schema: _Schema, context: _Context
) -> None:
    """Delete every row of ``models``, children before their parents.

    ``QuerySet.delete`` honours ``on_delete``, so a ``PROTECT`` between two
    models being wiped (dj-stripe has several) raises until the protecting
    side is gone. Retrying the refused models lets the order sort itself
    out; a pass that deletes nothing means a protector outside the set,
    and that is an error, not something to skip.
    """
    pending = list(models)
    while pending:
        refused: list[type[Model]] = []
        for model in pending:
            try:
                with transaction.atomic():
                    deleted = model._base_manager.all().delete()[0]
            except ProtectedError:
                refused.append(model)
                continue
            if deleted:
                label = model._meta.label
                context.report.deleted[f"{schema.name}: {label}"] += deleted
        if len(refused) == len(pending):
            names = sorted(m._meta.label for m in refused)
            raise ProtectedError(f"cannot delete {names}", set())
        pending = refused


def _switch_off_settings(
    schema: _Schema, public: str, context: _Context
) -> None:
    """Turn every ``rules.FORCED_OFF_SETTINGS`` row off in this schema.

    One ``UPDATE`` through ``_base_manager``, like ``_demo_emails``: not
    ``Setting.get``, whose cache is keyed by schema and on staging holds
    the previous database's values. Only a row that is on is touched, so
    a second run changes nothing.
    """
    if not _in_schema(Setting, schema.name, public):
        return
    switched = Setting._base_manager.filter(
        name__in=rules.FORCED_OFF_SETTINGS,
        value_type=Setting.TYPE_BOOL,
        value_bool=True,
    ).update(value_bool=False)
    if switched:
        context.report.switched_off[schema.name] += switched


def _lift_session_limits() -> None:
    """Let the CURRENT transaction run and compute for as long as it needs.

    Every session ends a statement after 30 s and a transaction idle for 10 s
    (``src/settings/database.py``), which protects the tables a request locks. This
    run computes between its queries for longer than that, and nothing else
    uses the scratch database it works on. ``SET LOCAL`` ends with the
    transaction, so the connection keeps its limits for whatever comes next.
    """
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
        cursor.execute("SET LOCAL statement_timeout = 0")


def _tenant_schemas() -> list[str]:
    public = get_public_schema_name()
    with schema_context(public):
        return list(
            Tenant.objects.exclude(schema_name=public)
            .order_by("schema_name")
            .values_list("schema_name", flat=True)
        )


def _assert_no_unknown_schema(known: list[str]) -> None:
    """Every schema in the database must be one this run scans.

    A schema with no ``Tenant`` row (an archived or half-dropped store)
    would be copied across, never scrubbed and never scanned.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT schema_name FROM information_schema.schemata")
        present = {name for (name,) in cursor.fetchall()}
    unknown = sorted(
        name
        for name in present - set(known) - _SYSTEM_SCHEMAS
        if not name.startswith("pg_")
    )
    if unknown:
        raise UnknownSchema(
            f"schemas with no tenant row would keep personal data: {unknown}"
        )


def _learn_schema(name: str, public: str, context: _Context) -> _Schema:
    """Read the CURRENT schema before any row of any schema is rewritten."""
    schema = _read_schema(name, public)
    context.report.kept_users[name] = len(schema.kept)
    context.present |= _kept_column_values(name, public)
    for model in rules.concrete_models():
        rule = rules.resolve(model)
        if isinstance(rule, rules.Scrub) and _in_schema(model, name, public):
            _learn_rows(model, rule, schema, context)
    return schema


def anonymise_database() -> Report:
    """Anonymise the whole database; staging only. Raises, rolling back,
    on any leftover."""
    require_staging()
    public = get_public_schema_name()
    context = _Context()
    tenants = _tenant_schemas()
    with transaction.atomic():
        _lift_session_limits()
        _assert_no_unknown_schema([public, *tenants])
        schemas: list[_Schema] = []
        for name in (public, *tenants):
            with schema_context(name):
                schemas.append(_learn_schema(name, public, context))
        for schema in schemas:
            name = schema.name
            with schema_context(name):
                wipe: list[type[Model]] = []
                for model in rules.concrete_models():
                    rule = rules.resolve(model)
                    if not _in_schema(model, name, public):
                        continue
                    if isinstance(rule, rules.Scrub):
                        changed = _scrub_rows(model, rule, schema, context)
                        if changed:
                            label = model._meta.label
                            context.report.scrubbed[f"{name}: {label}"] += (
                                changed
                            )
                        _clear_credentials(model, rule, schema, context)
                    elif isinstance(rule, rules.Delete) and not (
                        rule.tenant_only and name == public
                    ):
                        wipe.append(model)
                _delete_all(wipe, schema, context)
                _switch_off_settings(schema, public, context)
                _assert_credentials_blank(
                    [
                        model
                        for model in rules.concrete_models()
                        if _in_schema(model, name, public)
                    ],
                    name,
                )
        leaks: Counter[str] = Counter()
        if sought := context.canaries.without(context.present):
            for name in (public, *tenants):
                leaks.update(scan.scan_schema(name, sought))
        if leaks:
            raise ResidueFound(
                "original personal values survive in: "
                + ", ".join(
                    f"{where} x{n}" for where, n in sorted(leaks.items())
                )
            )
    return context.report
