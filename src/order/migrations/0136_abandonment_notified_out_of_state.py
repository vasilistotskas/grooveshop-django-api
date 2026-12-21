"""``StockReservation.abandonment_notified`` leaves the code (django#1082).

The checkout reminders are counted per cart now (``cart.CheckoutVisit``), so
nothing reads or writes the flag. The release still serving writes it on
every reservation, so this release must keep inserting without it:

1. a real ``AlterField`` gives the column ``db_default=False``, so an insert
   that omits it succeeds;
2. the column leaves the migration state only. The release after this one
   drops it (``contract_of``; ``docs/migrations.md``).
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0135_order_terms_version_backfill"),
    ]

    operations = [
        migrations.AlterField(
            model_name="stockreservation",
            name="abandonment_notified",
            field=models.BooleanField(
                db_default=False,
                default=False,
                help_text=(
                    "True if the customer has been emailed about this "
                    "abandoned reservation"
                ),
                verbose_name="Abandonment Notified",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="stockreservation",
                    name="abandonment_notified",
                ),
            ],
            database_operations=[],
        ),
    ]
