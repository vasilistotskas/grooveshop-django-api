"""A refund records which withdrawal statement it pays (django#1071).

Adds only: ``RefundAttempt.withdrawal`` (the statement a refund by lines was
made for), ``OrderWithdrawalItem.restocked`` (units put back for a
statement, with ``db_default`` so the release still serving, which never
names it, keeps inserting lines) and the check that bounds it by the
line's quantity. ``0127`` takes ``refunded_before`` out of the state.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0125_order_placed_settlement_backfill"),
    ]

    operations = [
        migrations.AddField(
            model_name="orderwithdrawalitem",
            name="restocked",
            field=models.PositiveIntegerField(
                db_default=0,
                default=0,
                editable=False,
                help_text=(
                    "Units of the line put back on the shelf for this "
                    "statement. Only the withdrawal service writes it."
                ),
                verbose_name="Restocked",
            ),
        ),
        migrations.AddField(
            model_name="refundattempt",
            name="withdrawal",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                help_text=(
                    "The withdrawal statement this share pays, set on every "
                    "share of a refund made for one; empty for any other "
                    "refund."
                ),
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="refund_attempts",
                to="order.orderwithdrawal",
                verbose_name="Withdrawal statement",
            ),
        ),
        migrations.AddConstraint(
            model_name="orderwithdrawalitem",
            constraint=models.CheckConstraint(
                condition=models.Q(("restocked__lte", models.F("quantity"))),
                name="order_wd_item_restocked_lte_qty",
            ),
        ),
    ]
