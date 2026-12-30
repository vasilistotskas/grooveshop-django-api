"""Remove a staff member's authenticators, so their next login enrols a
new one.

For a lost authenticator with no recovery codes left. Run it with access
to the cluster, through grooveshop-infrastructure/scripts/manage-pod.py,
never from the web::

    manage.py reset_staff_mfa owner@example.com

It ends the account's sessions and staff tokens, which the removed
authenticator opened, and mails the person. The password stays: until the next
login it alone opens the enrolment, so the person signs in soon.
"""

from django.core.management.base import BaseCommand, CommandError
from django_tenants.utils import get_public_schema_name, schema_context

from admin import staff_mfa
from tenant import staff_login_limits
from user.models import UserAccount


class Command(BaseCommand):
    help = (
        "Remove every authenticator of a staff member so their next "
        "admin login enrols a new one."
    )

    def add_arguments(self, parser):
        parser.add_argument("email")

    def handle(self, *args, email: str, **options):
        with schema_context(get_public_schema_name()):
            user = UserAccount.objects.filter(email__same_mailbox=email).first()
        if user is None:
            raise CommandError(f"No platform user with the email {email}.")
        removed = staff_mfa.reset(user)
        # The operator is unlocking the account: wrong passwords too.
        staff_login_limits.clear_account(user.email)
        self.stdout.write(
            f"Removed {removed} authenticator(s) of {user.email}; the next "
            "admin login sets up a new one."
        )
