"""Drop ``order_orderwithdrawalitem.refunded_before``: the contract of
``0127``.

The release that shipped ``0127`` neither reads nor writes the column, and it
is what runs when this one migrates. The reverse adds the column back as
``0127`` left it; it held a count nothing reads, so no value is restored.
"""

from django.db import migrations


class Migration(migrations.Migration):
    contract_of = [("order", "0127_withdrawal_item_refunded_before_out_of_state")]

    dependencies = [
        ("order", "0129_withdrawal_refunded_by_backfill"),
    ]

    operations = [
        migrations.RunSQL(
            "ALTER TABLE order_orderwithdrawalitem "
            "DROP COLUMN IF EXISTS refunded_before",
            reverse_sql=(
                "ALTER TABLE order_orderwithdrawalitem ADD COLUMN "
                "refunded_before integer NOT NULL DEFAULT 0 "
                "CHECK (refunded_before >= 0)"
            ),
        ),
    ]
