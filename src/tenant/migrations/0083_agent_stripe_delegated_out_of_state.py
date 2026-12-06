from django.db import migrations, models


class Migration(migrations.Migration):
    """Retire ``agent_stripe_delegated_enabled`` (expand).

    ``confirm_agent_payment``, the only reader of the flag, is gone, and the
    tenant resolve response no longer serves it. The column stays for the
    release still serving during the rollout, which names it on every read
    and save of a store (and of its history row); it first gets a database
    default, so this release's INSERTs, which no longer name it, still
    succeed. Then the field leaves Django's state only. The next release
    drops both columns.
    """

    dependencies = [("tenant", "0082_ai_usage_builder_feature")]

    operations = [
        migrations.AlterField(
            model_name="tenant",
            name="agent_stripe_delegated_enabled",
            field=models.BooleanField(default=False, db_default=False),
        ),
        migrations.AlterField(
            model_name="historicaltenant",
            name="agent_stripe_delegated_enabled",
            field=models.BooleanField(default=False, db_default=False),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="tenant", name="agent_stripe_delegated_enabled"
                ),
                migrations.RemoveField(
                    model_name="historicaltenant",
                    name="agent_stripe_delegated_enabled",
                ),
            ],
            database_operations=[],
        ),
    ]
