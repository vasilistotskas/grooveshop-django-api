from django.db import migrations

# The release that served while 0077 rolled out still named the old column on
# every save, so a key it wrote there after 0077's copy is moved now, the way
# 0077 and 0078 moved the others (gemini, its lite model, effort low). A store
# that already has a profile keeps it: its profile is newer than that write.
RECOPY_LATE_WRITES = """
UPDATE tenant_tenant
SET ai_provider = 'gemini',
    ai_model = 'gemini-3.5-flash-lite',
    ai_reasoning_effort = 'low',
    ai_api_key = chat_api_key_encrypted
WHERE chat_api_key_encrypted <> '' AND ai_provider = ''
"""

RESTORE_SQL = (
    "ALTER TABLE tenant_tenant ADD COLUMN chat_api_key_encrypted "
    "varchar(255) NOT NULL DEFAULT ''"
)


class Migration(migrations.Migration):
    """Drop ``tenant_tenant.chat_api_key_encrypted`` (contract of 0077).

    0077 copied the chat key into the AI profile, blanked the column and took
    the field out of Django's state; the release that runs it (v3.276.0) is
    in production, so nothing reads or writes the column any more.
    """

    contract_of = [("tenant", "0077_chat_api_key_into_ai_profile")]

    dependencies = [("tenant", "0079_tenant_ai_usage_budget")]

    operations = [
        migrations.RunSQL(
            sql=[
                RECOPY_LATE_WRITES,
                "ALTER TABLE tenant_tenant "
                "DROP COLUMN IF EXISTS chat_api_key_encrypted",
            ],
            reverse_sql=[RESTORE_SQL],
        ),
    ]
