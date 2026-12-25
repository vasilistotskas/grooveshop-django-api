"""Migration operations about a store that several apps share.

Migrations import them, so what one does never changes.
"""

from __future__ import annotations

from datetime import timedelta

from django.db import migrations
from django.utils import timezone
from django_tenants.utils import get_public_schema_name

#: By then the pods and workers of the new release have replaced the old.
AFTER_THE_DEPLOY = timedelta(minutes=15)

# Django names an FK constraint with a hash suffix: look it up.
_FIND_CONSTRAINT = """
    SELECT con.conname
    FROM pg_constraint con
    JOIN pg_class rel ON rel.oid = con.conrelid
    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
    WHERE rel.relname = %s
      AND con.contype = 'f'
      AND nsp.nspname = %s
      AND pg_get_constraintdef(con.oid) LIKE %s
"""


def drop_actor_fk(table: str, column: str) -> migrations.RunPython:
    """Drop the FK from ``table.column`` to the store's user table.

    A staff member is a public-schema identity, so the store's user table
    cannot hold their id (``tenant.staff_actors``): with the constraint the save fails for a staff
    member the store has no copy of, and where it passes it only passes
    because a shopper has that id. Only store schemas have the constraint
    to drop, and the data (a plain id) is untouched. Idempotent; the
    reverse does nothing, because re-adding it would fail on exactly the
    rows this exists for.
    """

    def forwards(apps, schema_editor):
        connection = schema_editor.connection
        schema = getattr(connection, "schema_name", None)
        if schema is None or schema == get_public_schema_name():
            return
        with connection.cursor() as cursor:
            cursor.execute(
                _FIND_CONSTRAINT,
                [table, schema, f"FOREIGN KEY ({column})%"],
            )
            row = cursor.fetchone()
            if row is not None:
                cursor.execute(
                    f'ALTER TABLE "{schema}"."{table}" '
                    f'DROP CONSTRAINT "{row[0]}"'
                )

    return migrations.RunPython(
        forwards, migrations.RunPython.noop, elidable=False
    )


def queue_price_run() -> migrations.RunPython:
    """Record every product's price again once the new release serves.

    For a release that changes what a price counts: until the nightly
    ``product.tasks.reevaluate_price_episodes`` a page would show a price
    the cart does not charge. The run waits in ``DeferredDispatch``, the
    queue in the database, which the sweep publishes. A store with no
    products, as one being provisioned, needs none. The migration depends on
    ``tenant.0068_deferred_dispatch`` and on a ``product`` migration.
    """

    def forwards(apps, schema_editor):
        if not apps.get_model("product", "Product").objects.exists():
            return
        schema_name = schema_editor.connection.schema_name
        apps.get_model("tenant", "DeferredDispatch").objects.create(
            task_name="product.tasks.reevaluate_price_episodes",
            headers={"_schema_name": schema_name},
            schema_name=schema_name,
            next_attempt_at=timezone.now() + AFTER_THE_DEPLOY,
        )

    return migrations.RunPython(forwards, migrations.RunPython.noop)
