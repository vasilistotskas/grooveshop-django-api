"""Retire ``agent_stripe_delegated_enabled``, step two of two.

0083 (in production since 2026-12-06, release 3.292.11) took the field out of
Django's state on the tenant and its history, leaving both columns with a
database default so the release before it could keep writing them through that
rollout. That release is gone and no code references the field, so this drops
the columns.

``RunSQL`` rather than ``RemoveField`` because the field is already gone from
state. Nothing reads the value (the delegated agent payment it switched on was
removed), so the reverse re-creates the columns in the shape 0083 left them.
"""

from django.db import migrations

TABLES = ("tenant_tenant", "tenant_historicaltenant")

COLUMN = "agent_stripe_delegated_enabled"
DEFINITION = "boolean NOT NULL DEFAULT false"


class Migration(migrations.Migration):
    contract_of = [("tenant", "0083_agent_stripe_delegated_out_of_state")]

    dependencies = [("tenant", "0083_agent_stripe_delegated_out_of_state")]

    operations = [
        migrations.RunSQL(
            sql=" ".join(
                f"ALTER TABLE IF EXISTS {table} DROP COLUMN IF EXISTS {COLUMN};"
                for table in TABLES
            ),
            reverse_sql=" ".join(
                f"ALTER TABLE IF EXISTS {table} "
                f"ADD COLUMN IF NOT EXISTS {COLUMN} {DEFINITION};"
                for table in TABLES
            ),
        ),
    ]
