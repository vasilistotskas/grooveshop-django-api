"""The preflight judges every schema from its own record of what serves.

``migrate_schemas`` migrates ``public`` first, then each store, and the pods
roll only once the whole hook passed: a deploy that stopped half way leaves
``public`` holding all of it and the stores part of it, while the release
before it still serves every schema. ``record_serving_migrations`` (the
PostSync hook) recorded that release in each schema; the preflight leaves out
what each schema applied beyond its record, with the real router deciding
which operations a schema runs (``shipping`` is a store app, so ``public``
has no finding for it). Each case migrates inside the test's transaction.
"""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django_tenants.utils import get_public_schema_name, schema_context

from core.db.serving_migrations import schema_names
from tests.utils.migrations import migrate

NOTIFICATION_SERVES = (
    "notification",
    "0020_remove_german_translations_after_rollout",
)
NOTIFICATION_COLUMN = ("notification", "0021_dispatch_key_pushed_at")
SHIPPING_SERVES = ("shipping", "0026_shipping_rate_zone_rerun")
SHIPPING_EXPAND = ("shipping", "0027_shipping_rate_country_out_of_state")


def _stores() -> list[str]:
    names = schema_names(connection)
    connection.set_schema_to_public()
    return names[1:]


def _migrate_in(schema_name: str, *targets: tuple[str, str]) -> None:
    with schema_context(schema_name):
        migrate(*targets)


def _migrate_to_the_end(schema_name: str) -> None:
    with schema_context(schema_name):
        migrate(*MigrationLoader(connection).graph.leaf_nodes())


def _served_at(target: tuple[str, str]) -> None:
    """Every schema at ``target``, recorded as the release that serves."""
    for schema_name in [get_public_schema_name(), *_stores()]:
        _migrate_in(schema_name, target)
    call_command("record_serving_migrations", stdout=StringIO())


@pytest.mark.django_db
def test_a_retry_with_public_done_and_a_store_half_done_passes(mt_tenant):
    _served_at(NOTIFICATION_SERVES)
    _migrate_to_the_end(get_public_schema_name())
    _migrate_in(mt_tenant.schema_name, NOTIFICATION_COLUMN)
    out = StringIO()

    call_command("migration_preflight", stdout=out, stderr=StringIO())

    public = get_public_schema_name()
    note = "applied that the serving release does not have"
    assert out.getvalue().splitlines() == [
        f"{public}: 2 pending, 2 {note}",
        *(
            f"{name}: 2 pending, 1 {note}"
            if name == mt_tenant.schema_name
            else f"{name}: 2 pending"
            for name in _stores()
        ),
        "migration preflight: safe",
    ]


@pytest.mark.django_db
def test_a_contract_naming_an_expand_no_pod_serves_blocks_every_store(
    mt_tenant,
):
    # The deploy applied its expand everywhere, then failed after
    # ``migrate_schemas``: the release before it still serves.
    _served_at(SHIPPING_SERVES)
    _migrate_to_the_end(get_public_schema_name())
    for name in _stores():
        _migrate_in(name, SHIPPING_EXPAND)
    err = StringIO()

    with pytest.raises(CommandError, match="would break the release"):
        call_command("migration_preflight", stdout=StringIO(), stderr=err)

    assert err.getvalue().splitlines() == [
        (
            "BLOCK shipping.0028_shipping_rate_drop_country_column: Raw SQL "
            "operation"
        ),
        (
            "      contract_of shipping.0027_shipping_rate_country_out_of_state "
            "is pending in this same deploy; deploy the release that contains "
            "it first"
        ),
        f"      schemas: {', '.join(_stores())}",
    ]
