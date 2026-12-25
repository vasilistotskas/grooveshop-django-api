"""Lift the daily limits of one address (``user.code_attempts``): the wrong codes
entered for it and the mails sign-ups sent it, which otherwise end by themselves
24 hours after the first one::

    kubectl exec ... -- python manage.py clear_address_limits \\
        customer@example.com --tenant <schema>
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from core.management.tenant_mixin import TenantCommandMixin
from user import code_attempts


class Command(TenantCommandMixin, BaseCommand):
    help = "Lift the daily limits on the codes and sign-up mails of an address."
    require_tenant_scope = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument("email")

    def handle(self, *args, email: str, **options):
        for context in self.iter_tenant_contexts(options):
            with context:
                cleared = code_attempts.clear_limits(email)
            self.stdout.write(
                f"Cleared: {', '.join(cleared)}"
                if cleared
                else "Nothing was counted for this address."
            )
