"""Drop ``created_by_staff_id`` of a suppression, step two of two.

0013 took the field out of Django's state on ``emails.EmailSuppression`` and
left the column. Nothing ever wrote it, so there is nothing to copy first.

``RunSQL`` rather than ``RemoveField`` because the field is already gone from
state. The reverse re-creates the column in the shape 0013 left it: nullable
and empty.
"""

from django.db import migrations


class Migration(migrations.Migration):
    contract_of = [("emails", "0013_remove_manual_suppression")]

    dependencies = [("emails", "0013_remove_manual_suppression")]

    operations = [
        migrations.RunSQL(
            sql=(
                "ALTER TABLE IF EXISTS emails_emailsuppression "
                "DROP COLUMN IF EXISTS created_by_staff_id"
            ),
            reverse_sql=(
                "ALTER TABLE IF EXISTS emails_emailsuppression "
                "ADD COLUMN IF NOT EXISTS created_by_staff_id bigint NULL"
            ),
        ),
    ]
