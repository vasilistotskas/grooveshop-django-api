"""One guest newsletter row per mailbox and topic, ASCII case aside
(``email__same_mailbox``).

The expand step: ``user_sub_unique_guest_email_topic`` (``Lower("email")``
under the database collation) stays while the release before this one
serves, and is dropped by the next release's migration (``contract_of``
this one). Every pair the old index allows, the new one allows too, so no
stored row and no write of the serving release can refuse it:
``contract_of`` names the migration that release has applied, which made the
old index.
"""

from django.db import migrations, models

from core.db.migration_operations import AddUniqueConstraintAdaptively
from core.utils.email import AsciiLower


class Migration(migrations.Migration):
    # Lets the PreSync job build CONCURRENTLY; see AddUniqueConstraintAdaptively.
    atomic = False
    contract_of = [("user", "0030_newsletter_guest_subscriptions")]

    dependencies = [
        ("user", "0044_photo_removal_drop_media_flushed_column"),
    ]

    operations = [
        AddUniqueConstraintAdaptively(
            model_name="usersubscription",
            constraint=models.UniqueConstraint(
                AsciiLower("email"),
                models.F("topic"),
                condition=models.Q(("user__isnull", True)),
                name="user_sub_unique_guest_mailbox_topic",
            ),
        ),
    ]
