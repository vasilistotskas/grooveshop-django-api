"""What a refund by lines claimed for each of its lines, on every row of it.

Which units a refund has paid for is decided by whether it still holds what it
claimed (``order.refunds.refund_lines.paid_units``), and a reversal scales the
rows down, so the claim cannot be read back from them. ``0133`` fills the rows
already there.

The release before this one does not write the columns, so a refund by lines
it makes while this one rolls out has 0 in ``line_claimed``. Only staff make
one, in the order's refund dialog. Until it is filled, its units count for it
whatever it still holds, and what it holds counts as left over too, which pays
for as many again: fewer units are offered than are owed. As soon as the last pod of the release before has
gone, look for rows with ``kind = 'goods'``, ``quantity > 0`` and
``line_claimed = 0``: ``record_claims`` of ``0133`` run again fills them.
Then run ``WithdrawalService.recheck_statements`` on those orders: a
statement may have been closed on the wrong count.

The help text of ``quantity`` changes no column.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0131_withdrawal_refunded_by_status_check"),
    ]

    operations = [
        migrations.AddField(
            model_name="creditallocation",
            name="line_claimed",
            field=models.DecimalField(
                db_default=0,
                decimal_places=2,
                default=0,
                help_text=(
                    "Of a refund by lines, what the whole refund claimed for "
                    "the line, the same on each of its rows: a refund that "
                    "holds less has not paid for all its units."
                ),
                max_digits=11,
                verbose_name="Claimed for the line",
            ),
        ),
        migrations.AddField(
            model_name="creditallocation",
            name="line_carried",
            field=models.DecimalField(
                db_default=0,
                decimal_places=2,
                default=0,
                help_text=(
                    "Of a refund by lines, what earlier refunds of the line "
                    "had already paid towards its units, the same on each of "
                    "its rows."
                ),
                max_digits=11,
                verbose_name="Carried to the line",
            ),
        ),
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
    ]
