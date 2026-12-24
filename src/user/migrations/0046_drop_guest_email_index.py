"""Drop ``user_sub_unique_guest_email_topic`` (``Lower("email")`` under the
database collation), which folds more letters than a mailbox does.

The contract step of ``0045_guest_mailbox_unique``: its index over
``AsciiLower("email")`` holds one guest row per mailbox and topic, and the
release that added it serves in production. No code reads the old one.
"""

from django.db import migrations


class Migration(migrations.Migration):
    contract_of = [("user", "0045_guest_mailbox_unique")]

    dependencies = [
        ("user", "0045_guest_mailbox_unique"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="usersubscription",
            name="user_sub_unique_guest_email_topic",
        ),
    ]
