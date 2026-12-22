"""Drop the ``CHECKOUT_ABANDONMENT_HOURS`` setting (django#1082).

``CHECKOUT_ABANDONMENT_REMINDER_HOURS`` replaces it and is off until a store
enters its hours. The old number is not carried over: a reminder is marketing
email, and with a trigger that works it would start by itself on the deploy.

Only deletes the rows. The release still serving reads the setting with its
declared default, so it keeps working until it is replaced.

Reverse is a no-op: the code that read the setting is gone.
"""

from django.db import migrations


def drop_setting(apps, schema_editor):
    Setting = apps.get_model("extra_settings", "Setting")
    Setting.objects.using(schema_editor.connection.alias).filter(
        name="CHECKOUT_ABANDONMENT_HOURS"
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("cart", "0016_checkout_visit"),
        ("extra_settings", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(drop_setting, migrations.RunPython.noop),
    ]
