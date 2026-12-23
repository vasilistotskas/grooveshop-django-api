from django.db import migrations


class Migration(migrations.Migration):
    """``YouTubeVideo`` is the ``videos`` app's now. State only: its table
    stays as it is, under its name, and the release still serving reads it."""

    dependencies = [
        ("blog", "0050_youtube_video"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.DeleteModel(name="YouTubeVideo")],
        ),
    ]
