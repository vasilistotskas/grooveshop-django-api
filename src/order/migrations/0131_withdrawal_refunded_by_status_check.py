"""Tie ``OrderWithdrawal.refunded_by`` to ``status``: a statement says what
made it refunded exactly while it is refunded.

``0128`` added the column and ``0129`` filled it; the release that shipped
them writes both together (``WithdrawalService._write``), so it is the one that
obeys the check (``contract_of``). The release before it did not, and wrote
its statements while that one rolled out. No store held a statement when this
migration was written, so there is no such row to repair; one would fail the
migration and leave the database as it was.

The help text of ``CreditAllocation.quantity`` changes no column.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    contract_of = [("order", "0129_withdrawal_refunded_by_backfill")]

    dependencies = [
        ("order", "0130_drop_withdrawal_item_refunded_before"),
    ]

    operations = [
        migrations.AlterField(
            model_name="creditallocation",
            name="quantity",
            field=models.PositiveIntegerField(
                db_default=0,
                default=0,
                help_text=(
                    "Units of the line the refund asked for, the same on "
                    "each of its rows: count them once per refund."
                ),
                verbose_name="Quantity",
            ),
        ),
        migrations.AddConstraint(
            model_name="orderwithdrawal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("status", "refunded"),
                        models.Q(("refunded_by", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("status", "refunded"), _negated=True),
                        ("refunded_by", ""),
                    ),
                    _connector="OR",
                ),
                name="order_withdrawal_refunded_by_status",
            ),
        ),
    ]
