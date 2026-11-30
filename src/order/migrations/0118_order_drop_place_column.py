"""Drop the ``order_order.place`` column - step two of two.

``0117_order_drop_place_from_state`` took the field out of Django's state;
the release that shipped it has been the one serving production, so no pod
selects the column any more. The column never held a value (no flow wrote
it), so there is nothing to copy. The reverse adds it back empty.
"""

from django.db import migrations


class Migration(migrations.Migration):
    contract_of = [("order", "0117_order_drop_place_from_state")]
    dependencies = [("order", "0117_order_drop_place_from_state")]

    operations = [
        migrations.RunSQL(
            "ALTER TABLE order_order DROP COLUMN IF EXISTS place",
            reverse_sql=(
                "ALTER TABLE order_order "
                "ADD COLUMN place varchar(255) NOT NULL DEFAULT ''"
            ),
        ),
    ]
