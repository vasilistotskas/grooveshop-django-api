"""``CHECKOUT_ABANDONMENT_REMINDER_HOURS`` replaces
``CHECKOUT_ABANDONMENT_HOURS`` (django#1082).

The old setting was one number of hours; the new one lists a step per
reminder. A store that had changed the number keeps it as its one step,
inside what the new setting accepts (1 to 168). A store on the old default (2)
needs no row here: ``post_migrate`` creates the setting with its default,
``[2]``, the same moment.

The old rows are deleted. The release still serving reads them with the
declared default, so it keeps working until it is replaced.

Reverse is a no-op: the code that read the old setting is gone.
"""

from django.db import migrations

OLD = "CHECKOUT_ABANDONMENT_HOURS"
NEW = "CHECKOUT_ABANDONMENT_REMINDER_HOURS"
OLD_DEFAULT = 2
MIN_HOURS, MAX_HOURS = 1, 168


def carry_over(apps, schema_editor):
    Setting = apps.get_model("extra_settings", "Setting")
    rows = Setting.objects.using(schema_editor.connection.alias)
    old = rows.filter(name=OLD).values_list("value_int", flat=True).first()
    if old is not None and old != OLD_DEFAULT:
        hours = min(max(old, MIN_HOURS), MAX_HOURS)
        rows.update_or_create(
            name=NEW,
            defaults={"value_type": "json", "value_json": [hours]},
        )
    rows.filter(name=OLD).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("cart", "0016_checkout_visit"),
        ("extra_settings", "0008_auto_20221024_0717"),
    ]

    operations = [
        migrations.RunPython(carry_over, migrations.RunPython.noop),
    ]
