"""The floor of a purchase's withdrawal period, as a CHECK.

The release serving while 0012 and this run writes no
``withdrawal_period_days``: its rows take the column's database default,
which is the floor, so none of its writes can break the constraint.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    contract_of = [("giftcard", "0011_giftcardpurchase_language_code")]

    dependencies = [
        ("giftcard", "0012_gift_card_withdrawal"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="giftcardpurchase",
            constraint=models.CheckConstraint(
                condition=models.Q(("withdrawal_period_days__gte", 14)),
                name="giftcard_purchase_wd_days_min",
            ),
        ),
    ]
