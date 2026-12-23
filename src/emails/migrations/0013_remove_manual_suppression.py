from django.db import migrations, models


class Migration(migrations.Migration):
    """Expand: nothing adds a hold by hand, so the reason ``manual`` goes and
    ``created_by_staff_id`` leaves the state; its column, already nullable, is
    dropped in a later release."""

    dependencies = [
        ("emails", "0012_opt_out_except_types"),
    ]

    operations = [
        migrations.AlterField(
            model_name="emailsuppression",
            name="reason",
            field=models.CharField(
                choices=[
                    ("hard_bounce", "Hard bounce"),
                    ("complaint", "Spam complaint"),
                    ("provider", "Suppressed by the provider"),
                ],
                max_length=16,
                verbose_name="Reason",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="emailsuppression",
                    name="created_by_staff_id",
                ),
            ],
            database_operations=[],
        ),
    ]
