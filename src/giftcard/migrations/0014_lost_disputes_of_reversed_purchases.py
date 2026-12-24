"""Mark the purchases a lost dispute reversed before ``dispute_status`` was
recorded.

Until now a completed purchase was cancelled by two things only: refunds that
reached its price, or a dispute lost. One that is cancelled with less refunded
was therefore lost, and must read so: a refund of it that fails is not paid
again, and what it lost stays recorded.
"""

from django.db import migrations, models


def mark_lost_disputes(apps, schema_editor):
    purchase_model = apps.get_model("giftcard", "GiftCardPurchase")
    purchase_model.objects.filter(
        status="CANCELED",
        dispute_status="",
        refunded_amount__lt=models.F("amount"),
        gift_cards__isnull=False,
    ).update(dispute_status="LOST")


class Migration(migrations.Migration):
    dependencies = [
        ("giftcard", "0013_gift_card_purchase_period_check"),
    ]

    operations = [
        migrations.RunPython(mark_lost_disputes, migrations.RunPython.noop),
    ]
