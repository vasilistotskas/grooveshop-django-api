"""An order may have a second receipt, and a second settlement credit.

Only loosens: the stricter rules of ``0146`` and ``0147`` are in place. A pod
of the release before reads an order's one receipt as it did; the second one is
written by this release alone, when staff put a sale back.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0147_credit_one_settlement_per_receipt"),
    ]

    operations = [
        migrations.AlterField(
            model_name="invoice",
            name="order",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="receipts",
                to="order.order",
                verbose_name="Order",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="retailcredit",
            name="credit_one_settlement_per_order",
        ),
    ]
