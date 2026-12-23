"""Drop ``media_flushed_at``, step two of two.

0043 (in production since release 3.330.1) took the field out of Django's
state on ``user.PhotoRemoval`` and left the column. That release asks the
media service for nothing and reads ``purge_from`` instead, so there is
nothing to copy first.

``RunSQL`` rather than ``RemoveField`` because the field is already gone from
state. The reverse re-creates the column in the shape 0043 left it: nullable
and empty.
"""

from django.db import migrations


class Migration(migrations.Migration):
    contract_of = [("user", "0043_photo_removal_purge_from")]

    dependencies = [("user", "0043_photo_removal_purge_from")]

    operations = [
        migrations.RunSQL(
            sql=(
                "ALTER TABLE IF EXISTS user_photoremoval "
                "DROP COLUMN IF EXISTS media_flushed_at"
            ),
            reverse_sql=(
                "ALTER TABLE IF EXISTS user_photoremoval "
                "ADD COLUMN IF NOT EXISTS media_flushed_at "
                "timestamp with time zone NULL"
            ),
        ),
    ]
