"""Record what made a withdrawal statement refunded.

``refunded_by`` is ``refunds`` when the settled refunds made for it paid for
all of it, ``staff`` when staff confirmed money paid back elsewhere, and empty
before either. A refund reported failed after it settled reopens only a
statement its refunds settled; staff's word stands.

``db_default`` keeps the release still serving working while this one rolls
out: its inserts and status writes leave the column empty. ``0129`` fills the
statements already refunded. A check tying the column to ``status`` comes in
the next release, once no code that leaves it empty is serving.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0127_withdrawal_item_refunded_before_out_of_state"),
    ]

    operations = [
        migrations.AddField(
            model_name="orderwithdrawal",
            name="refunded_by",
            field=models.CharField(
                blank=True,
                choices=[("refunds", "Settled refunds"), ("staff", "Staff")],
                db_default="",
                default="",
                editable=False,
                help_text=(
                    "What made the statement refunded: its settled refunds, "
                    "or staff confirming money paid back elsewhere. Empty "
                    "until then."
                ),
                max_length=10,
                verbose_name="Refunded by",
            ),
        ),
    ]
