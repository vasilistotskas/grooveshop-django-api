from django.db import migrations


class Migration(migrations.Migration):
    """Expand: ``GiftCardDispute`` names a purchase's disputes, so nothing
    writes this column any more. It has a database default, so the release
    that still writes it and this one can run side by side, and it leaves the
    state; the next release drops it."""

    dependencies = [
        ("giftcard", "0017_disputes_of_purchases"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="giftcardpurchase",
                    name="dispute_id",
                ),
            ],
            database_operations=[],
        ),
    ]
