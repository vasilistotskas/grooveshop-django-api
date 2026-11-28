from django.db import migrations

# The type EncryptedCharField gave it (text: a Fernet token outgrows the
# field's max_length).
RESTORE_SQL = (
    "ALTER TABLE tenant_tenant ADD COLUMN chat_api_key_encrypted "
    "text NOT NULL DEFAULT ''"
)


class Migration(migrations.Migration):
    """Drop ``tenant_tenant.chat_api_key_encrypted`` (contract of 0077).

    0077 copied the chat key into the AI profile, blanked the column and took
    the field out of Django's state; the release that runs it (v3.276.0) is in
    production, so nothing reads or writes the column any more. Nothing is
    copied first: production and staging held no value in it on 2026-11-28
    (counted read-only before this shipped), so the release that served
    during 0077's rollout wrote none back, and that release no longer runs.
    """

    contract_of = [("tenant", "0077_chat_api_key_into_ai_profile")]

    dependencies = [("tenant", "0079_tenant_ai_usage_budget")]

    operations = [
        migrations.RunSQL(
            "ALTER TABLE tenant_tenant "
            "DROP COLUMN IF EXISTS chat_api_key_encrypted",
            reverse_sql=RESTORE_SQL,
        ),
    ]
