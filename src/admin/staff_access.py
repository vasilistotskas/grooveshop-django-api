"""What a staff member's sign-in handed out, and ending it with the password.

A session ends by itself when the password does: Django checks it against a
hash of the password. A staff token carries no such hash, and an AI app's
token may carry none, so whatever sets a staff password goes through
``saving_password``: the person's own change, the reset link and ``manage.py
changepassword``."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from django.db import transaction
from django_tenants import utils as tenant_utils

from tenant.models import PlatformStaffToken
from user.services import logins


def end_tokens(user: Any) -> None:
    """End every staff token of *user* and every AI app they connected. Both
    are in ``public``, which the caller has bound, in the transaction of the
    change that ends them."""
    PlatformStaffToken.objects.filter(user_id=user.pk).delete()
    logins.end_agent_access(user)


@contextmanager
def saving_password(user: Any) -> Generator[None]:
    """Save a new password of *user* inside: in ``public``, where staff
    accounts are, and with what the old one handed out ended in the same
    transaction. If either fails, neither happened."""
    with (
        tenant_utils.schema_context(tenant_utils.get_public_schema_name()),
        transaction.atomic(),
    ):
        yield
        end_tokens(user)
