"""Give the dispute a purchase recorded until now a row of its own.

Its start was not recorded, so ``opened_at`` stays empty. A purchase that
names a dispute and says nothing of how it stands was disputed before that was
recorded; nothing is known to copy.
"""

from django.db import migrations


def record_disputes(apps, schema_editor):
    purchase_model = apps.get_model("giftcard", "GiftCardPurchase")
    dispute_model = apps.get_model("giftcard", "GiftCardDispute")
    for purchase in purchase_model.objects.exclude(dispute_status="").iterator():
        # A purchase marked lost by 0014 has no id of its dispute: the
        # payment's own, which Viva names it by.
        dispute_model.objects.get_or_create(
            purchase=purchase,
            dispute_id=purchase.dispute_id
            or purchase.provider_transaction_id
            or purchase.payment_id,
            defaults={"status": purchase.dispute_status},
        )


class Migration(migrations.Migration):
    dependencies = [
        ("giftcard", "0016_dispute_hold_and_refused_delivery"),
    ]

    operations = [
        migrations.RunPython(record_disputes, migrations.RunPython.noop),
    ]
