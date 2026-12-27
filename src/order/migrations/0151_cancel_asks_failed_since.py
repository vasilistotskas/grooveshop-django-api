"""When myDATA began to fail the questions about a document's cancel."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0150_more_than_one_receipt_per_order"),
    ]

    operations = [
        migrations.AddField(
            model_name=document,
            name="cancel_asks_failed_since",
            field=models.DateTimeField(
                blank=True,
                help_text="When the first question to myDATA about a cancel of this document failed: myDATA refused the store's credentials, or did not list the document. Cleared when myDATA answers one, or the document is left to staff.",
                null=True,
                verbose_name="Cancel Asks Failed Since",
            ),
        )
        for document in ("invoice", "retailcredit", "returnreceipt")
    ]
