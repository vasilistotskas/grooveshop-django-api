from django.db import migrations, models


class Migration(migrations.Migration):
    """Expand: a removal says from when its images may be purged. Nothing asks
    the media service to drop them any more, so ``media_flushed_at`` leaves the
    state; its column, already nullable, is dropped in a later release."""

    dependencies = [
        ("user", "0042_recorded_marketing_refusal"),
    ]

    operations = [
        migrations.AddField(
            model_name="photoremoval",
            name="purge_from",
            field=models.DateTimeField(
                blank=True, null=True, verbose_name="Purge from"
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="photoremoval",
                    name="media_flushed_at",
                ),
            ],
            database_operations=[],
        ),
    ]
