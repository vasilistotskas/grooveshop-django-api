"""When each owner was last told that one of the store's inboxes is
suppressed (django#1130): a new table, so deploy-safe while the old release
serves."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("emails", "0007_log_test_sends"),
    ]

    operations = [
        migrations.CreateModel(
            name="EmailInboxNotice",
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
                    "address_hash",
                    models.CharField(max_length=64, verbose_name="Inbox hash"),
                ),
                (
                    "recipient_hash",
                    models.CharField(
                        max_length=64, verbose_name="Owner address hash"
                    ),
                ),
                ("notified_at", models.DateTimeField(verbose_name="Told at")),
            ],
            options={
                "verbose_name": "Inbox notice",
                "verbose_name_plural": "Inbox notices",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("address_hash", "recipient_hash"),
                        name="email_inbox_notice_once_per_owner",
                    )
                ],
            },
        ),
    ]
