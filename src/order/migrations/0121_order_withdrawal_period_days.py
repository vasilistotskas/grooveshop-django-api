"""An order keeps the withdrawal period it was placed under.

``withdrawal_period_days`` is ``max(14, RETURN_WINDOW_DAYS)`` read once, when
the order is placed. The column is added here with ``db_default=14`` (the
law's period), so the release still serving, which never names it, keeps
inserting orders while this one rolls out. ``0122`` copies each store's
current window onto its existing orders and ``0123`` validates the CHECK
that no order is below 14.

The column is a plain ``smallint``: a ``PositiveSmallIntegerField`` would
add an inline ``>= 0`` CHECK that PostgreSQL verifies on every row under
the ADD COLUMN's lock. The CHECK below is its one bound. It is added ``NOT VALID``: PostgreSQL then enforces it on every new
or changed row at once but does not scan the table under the lock an
``ADD CONSTRAINT`` would hold. Every row is at least 14 (the default, then
``max(14, ...)`` from ``0122``), so ``0123`` validates it under a lock that
lets reads and writes go on.
"""

from django.contrib.postgres.operations import AddConstraintNotValid
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0120_order_withdrawal"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="withdrawal_period_days",
            field=models.SmallIntegerField(
                db_default=14,
                default=14,
                editable=False,
                help_text=(
                    "Days after delivery the customer may withdraw from the "
                    "order, fixed when it was placed from the store's return "
                    "window. A later change of the return window does not "
                    "move it."
                ),
                verbose_name="Withdrawal period (days)",
            ),
        ),
        AddConstraintNotValid(
            model_name="order",
            constraint=models.CheckConstraint(
                condition=models.Q(("withdrawal_period_days__gte", 14)),
                name="order_withdrawal_days_min",
            ),
        ),
    ]
