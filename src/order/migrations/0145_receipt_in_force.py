"""An order's sale put back after it closed unpaid
(``order.lifecycle.kept_goods``): the moment, and which receipt it left."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0145_collections_named_by_their_parcel"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="superseded_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When this receipt, credited or canceled as the order closed, stopped being the order's: the customer had kept the goods, and the sale got a new one. Empty for the receipt in force.",
                null=True,
                verbose_name="Replaced by another receipt at",
            ),
        ),
        migrations.AddField(
            model_name="order",
            name="sale_restored_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When staff said that the customer of an order that had closed unpaid kept the goods and paid. The turnover report takes the sale back in at this moment.",
                null=True,
                verbose_name="Sale put back at",
            ),
        ),
    ]
