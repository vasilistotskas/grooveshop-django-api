"""Drop the order soft-delete columns that 0154 removed from Django's state.

PostgreSQL drops the index with is_deleted. The reverse restores the
index and gives every order the defaults left by 0154 (false and NULL).
"""

from django.db import migrations


class Migration(migrations.Migration):
    contract_of = [("order", "0154_retire_order_soft_delete")]

    dependencies = [("order", "0154_retire_order_soft_delete")]

    operations = [
        migrations.RunSQL(
            sql=(
                "ALTER TABLE order_order "
                "DROP COLUMN IF EXISTS is_deleted, "
                "DROP COLUMN IF EXISTS deleted_at"
            ),
            reverse_sql=(
                "ALTER TABLE order_order "
                "ADD COLUMN IF NOT EXISTS is_deleted boolean "
                "NOT NULL DEFAULT false, "
                "ADD COLUMN IF NOT EXISTS deleted_at "
                "timestamp with time zone NULL; "
                "CREATE INDEX IF NOT EXISTS order_order_is_deleted_7a64e927 "
                "ON order_order (is_deleted)"
            ),
        ),
    ]
