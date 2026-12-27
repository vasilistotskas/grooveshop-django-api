"""An order's sale put back after it closed unpaid
(``order.lifecycle.kept_goods``): the moment, and which receipt it left. And of
each myDATA document, that a cancel of it was sent and not answered."""

from django.db import migrations, models

CANCEL_UNANSWERED_AT = {
    "blank": True,
    "help_text": "When the latest cancel of this document was sent that AADE has not answered: it may hold it canceled. Cleared when AADE answers a cancel, or a lookup finds the cancellation or finds none.",
    "null": True,
    "verbose_name": "myDATA Cancel Unanswered At",
}


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0146_places_end_with_the_key"),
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
        *(
            migrations.AddField(
                model_name=document,
                name="mydata_cancel_unanswered_at",
                field=models.DateTimeField(**CANCEL_UNANSWERED_AT),
            )
            for document in ("invoice", "retailcredit", "returnreceipt")
        ),
    ]
