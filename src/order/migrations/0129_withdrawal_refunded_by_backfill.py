"""Fill ``refunded_by`` on the statements already refunded.

Every statement already refunded is staff's word: until this release the only
way to make one refunded was staff's "Mark as refunded"
(``WithdrawalService.mark_refunded``). Recorded so, a failed refund never
reopens it. Own
migration, as ``docs/migrations.md`` asks for a data migration. Reverse is a
no-op: dropping the column (``0128``) is the reverse.
"""

from django.db import migrations

#: ``OrderWithdrawalStatus.REFUNDED`` and ``OrderWithdrawalRefundedBy.STAFF``
#: when this migration was written, copied: a migration does not follow the
#: code it was written for.
REFUNDED = "refunded"
STAFF = "staff"


def record_staff(apps, schema_editor):
    OrderWithdrawal = apps.get_model("order", "OrderWithdrawal")
    OrderWithdrawal.objects.using(schema_editor.connection.alias).filter(
        status=REFUNDED, refunded_by=""
    ).update(refunded_by=STAFF)


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0128_withdrawal_refunded_by"),
    ]

    operations = [
        migrations.RunPython(record_staff, migrations.RunPython.noop),
    ]
