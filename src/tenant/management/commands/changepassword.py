"""Set a staff member's password at a terminal, in place of Django's command
of the same name, which would leave their staff tokens and AI apps working.

For an account that is in the wrong hands, or whose owner cannot reach the
reset email. Run it with access to the cluster, through
grooveshop-infrastructure/scripts/manage-pod.py, never from the web::

    manage.py changepassword owner@example.com

It ends the account's sessions, staff tokens and AI apps, and leaves the
authenticator app (``reset_staff_mfa``). It needs no cache, so it works while
Redis is down.
"""

import getpass

from django.contrib.auth.forms import SetPasswordForm
from django.core.management.base import BaseCommand, CommandError
from django_tenants import utils as tenant_utils

from admin import staff_access
from user.models import UserAccount


class Command(BaseCommand):
    help = (
        "Set the password of a staff member and end their sessions, staff "
        "tokens and AI apps."
    )
    # As Django's own: it has to run on a deployment that a check refuses.
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("email")

    def handle(self, *args, email: str, **options):
        with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
            user = UserAccount.objects.filter(email__same_mailbox=email).first()
        if user is None:
            raise CommandError(f"No platform user with the email {email}.")
        form = SetPasswordForm(
            user,
            {
                "new_password1": getpass.getpass("New password: "),
                "new_password2": getpass.getpass("New password (again): "),
            },
        )
        if not form.is_valid():
            raise CommandError(
                "\n".join(
                    str(message)
                    for messages in form.errors.values()
                    for message in messages
                )
            )
        with staff_access.saving_password(user):
            form.save()
        self.stdout.write(
            f"Changed the password of {user.email} and ended their sessions, "
            "staff tokens and AI apps."
        )
