"""Retire ``Order.place`` (a district no flow ever wrote) - step one of two.

The field has no writer and no rows, and the address's second line is
``address_line_2``. A deploy runs its migrations in the PreSync hook BEFORE
the new pods exist, and the previous release keeps selecting and inserting
``order_order.place`` until the rollout completes, so the column stays.

This migration drops the (city, place) index, gives the column a database
default so the new code's INSERTs (which no longer name it) still work, and
takes the field out of Django's STATE only. The physical ``DROP COLUMN`` is
the next migration (``contract_of``), shipped once this one runs in
production (``docs/migrations.md``). ``UserAccount.place`` stays.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("order", "0116_drop_payment_without_order_grace_setting")]

    operations = [
        migrations.RemoveIndex(
            model_name="order",
            name="order_address_location_ix",
        ),
        migrations.AlterField(
            model_name="order",
            name="place",
            field=models.CharField(
                blank=True,
                db_default="",
                default="",
                max_length=255,
                verbose_name="Place",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="order", name="place"),
            ],
            database_operations=[],
        ),
    ]
