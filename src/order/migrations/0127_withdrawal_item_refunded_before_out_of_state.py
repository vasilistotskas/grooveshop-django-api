"""``OrderWithdrawalItem.refunded_before`` leaves the code (django#1071).

The count of units a statement's refund was assumed to share with the
refunds before it is gone: a refund now names its statement
(``RefundAttempt.withdrawal``). The release still serving writes the column
on every statement line, so this release must keep inserting without it:

1. a real ``AlterField`` gives the column ``db_default=0``, so an insert that
   omits it succeeds;
2. the column leaves the migration state only. The release after this one
   drops it (``contract_of``; ``docs/migrations.md``).
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0126_withdrawal_refund_link"),
    ]

    operations = [
        migrations.AlterField(
            model_name="orderwithdrawalitem",
            name="refunded_before",
            field=models.PositiveIntegerField(
                db_default=0,
                default=0,
                editable=False,
                help_text=(
                    "Units of the line already refunded or restocked when "
                    "the statement was sent, so a refund made for the "
                    "statement is not counted a second time."
                ),
                verbose_name="Refunded before",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="orderwithdrawalitem",
                    name="refunded_before",
                ),
            ],
            database_operations=[],
        ),
    ]
