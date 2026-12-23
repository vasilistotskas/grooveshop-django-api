import django.core.validators
from django.db import migrations, models

import core.fields.url
import core.validators.url


class Migration(migrations.Migration):
    """``YouTubeVideo`` comes from the blog with its table as it is (state
    only, ``blog`` 0051); ``EmbeddedVideo`` is new."""

    initial = True

    dependencies = [
        ("blog", "0051_youtube_video_moves_to_videos"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="YouTubeVideo",
                    fields=[
                        ("video_id", models.CharField(max_length=11, primary_key=True, serialize=False, verbose_name="YouTube video ID")),
                        ("name", models.TextField(verbose_name="Name")),
                        ("description", models.TextField(blank=True, default="", verbose_name="Description")),
                        ("thumbnail_url", core.fields.url.WebURLField(max_length=500, validators=[core.validators.url.WebURLValidator(schemes=["https"])], verbose_name="Thumbnail URL")),
                        ("published_at", models.DateTimeField(verbose_name="Published at")),
                        ("duration", models.CharField(max_length=32, validators=[django.core.validators.RegexValidator("\\AP(?=.*[1-9])(\\d+D)?(T(?=\\d)(\\d+H)?(\\d+M)?(\\d+S)?)?\\Z")], verbose_name="Duration")),
                        ("fetched_at", models.DateTimeField(db_index=True, verbose_name="Fetched at")),
                    ],
                    options={
                        "verbose_name": "YouTube video",
                        "verbose_name_plural": "YouTube videos",
                        "db_table": "blog_youtubevideo",
                    },
                ),
            ],
        ),
        migrations.CreateModel(
            name="EmbeddedVideo",
            fields=[
                ("video_id", models.CharField(max_length=11, primary_key=True, serialize=False, verbose_name="YouTube video ID")),
                ("made_for_kids", models.BooleanField(help_text="Empty means not known, never no.", null=True, verbose_name="Made For Kids")),
                ("checked_at", models.DateTimeField(db_index=True, help_text="When YouTube last answered about the video.", null=True, verbose_name="Checked at")),
                ("seen_at", models.DateTimeField(help_text="When a text was last read that embeds the video.", verbose_name="Seen at")),
            ],
            options={
                "verbose_name": "Embedded video",
                "verbose_name_plural": "Embedded videos",
            },
        ),
    ]
