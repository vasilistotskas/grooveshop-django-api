"""Series and level on blog posts (django#1088, django#1089).

``blog_post_series_has_position`` is a CHECK on a table the serving release
writes, so it declares ``contract_of`` the newest blog migration that release
applied: that release names neither column, so every row it writes leaves
both NULL, which the check admits.
"""

import django.contrib.postgres.indexes
import django.db.models.constraints
import django.db.models.deletion
import parler.fields
import parler.models
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    contract_of = [("blog", "0051_youtube_video_moves_to_videos")]

    dependencies = [
        ("blog", "0051_youtube_video_moves_to_videos"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="BlogSeriesTranslation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "language_code",
                    models.CharField(
                        db_index=True, max_length=15, verbose_name="Language"
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        blank=True,
                        db_default="",
                        default="",
                        max_length=255,
                        verbose_name="Name",
                    ),
                ),
            ],
            options={
                "verbose_name": "Series Translation",
                "db_table": "blog_blogseries_translation",
                "db_tablespace": "",
                "managed": True,
                "default_permissions": (),
            },
            bases=(parler.models.TranslatedFieldsModelMixin, models.Model),
        ),
        migrations.AddField(
            model_name="blogpost",
            name="level",
            field=models.PositiveSmallIntegerField(
                blank=True,
                choices=[(1, "Easy"), (2, "Medium"), (3, "Advanced")],
                null=True,
                verbose_name="Level",
            ),
        ),
        migrations.AddField(
            model_name="blogpost",
            name="series_position",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="The lowest number is the first part. A post new to a series goes last. Change the order by dragging the posts on the series page.",
                null=True,
                verbose_name="Order in the series",
            ),
        ),
        migrations.CreateModel(
            name="BlogSeries",
            fields=[
                (
                    "created_at",
                    models.DateTimeField(
                        auto_now_add=True, verbose_name="Created At"
                    ),
                ),
                (
                    "updated_at",
                    models.DateTimeField(
                        auto_now=True, verbose_name="Updated At"
                    ),
                ),
                (
                    "uuid",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        unique=True,
                        verbose_name="UUID",
                    ),
                ),
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
            ],
            options={
                "verbose_name": "Series",
                "verbose_name_plural": "Blog Series",
                "ordering": ["-created_at"],
                "indexes": [
                    django.contrib.postgres.indexes.BTreeIndex(
                        fields=["created_at"], name="blogseries_created_at_ix"
                    ),
                    django.contrib.postgres.indexes.BTreeIndex(
                        fields=["updated_at"], name="blogseries_updated_at_ix"
                    ),
                ],
            },
            bases=(parler.models.TranslatableModelMixin, models.Model),
        ),
        migrations.AddField(
            model_name="blogpost",
            name="series",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="posts",
                to="blog.blogseries",
                verbose_name="Series",
            ),
        ),
        migrations.AddConstraint(
            model_name="blogpost",
            constraint=models.UniqueConstraint(
                deferrable=django.db.models.constraints.Deferrable["DEFERRED"],
                fields=("series", "series_position"),
                name="blog_post_series_position_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="blogpost",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("series__isnull", True),
                        ("series_position__isnull", True),
                    ),
                    models.Q(
                        ("series__isnull", False),
                        ("series_position__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="blog_post_series_has_position",
            ),
        ),
        migrations.AddField(
            model_name="blogseriestranslation",
            name="master",
            field=parler.fields.TranslationsForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="translations",
                to="blog.blogseries",
            ),
        ),
        migrations.AddConstraint(
            model_name="blogseriestranslation",
            constraint=models.UniqueConstraint(
                fields=("language_code", "master"),
                name="blog_blogseries_translation_uniq_lang",
            ),
        ),
    ]
