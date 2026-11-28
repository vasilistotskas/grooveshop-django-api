from django.db import migrations

# 0077 blanked the column, so a value in it now was written after that by the
# release still serving during 0077's rollout, which named it on every save: a
# Gemini chat key the merchant set or rotated then. It is the newest key for a
# store without a profile (given the profile 0077 and 0078 gave the others:
# gemini, its lite model, effort low) and for a store whose profile is still
# gemini (the key only). A store that has moved to another provider since keeps
# its profile: a Gemini key cannot serve it. In an UPDATE every right-hand side
# reads the row as it was, so the CASEs see the old provider.
RECOPY_LATE_WRITES = """
UPDATE tenant_tenant
SET ai_api_key = chat_api_key_encrypted,
    ai_model = CASE WHEN ai_provider = '' THEN 'gemini-3.5-flash-lite'
               ELSE ai_model END,
    ai_reasoning_effort = CASE WHEN ai_provider = '' THEN 'low'
                          ELSE ai_reasoning_effort END,
    ai_provider = 'gemini'
WHERE chat_api_key_encrypted <> '' AND ai_provider IN ('', 'gemini')
"""

# The type EncryptedCharField gave it (text: a Fernet token outgrows the
# field's max_length).
RESTORE_SQL = (
    "ALTER TABLE tenant_tenant ADD COLUMN chat_api_key_encrypted "
    "text NOT NULL DEFAULT ''"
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
