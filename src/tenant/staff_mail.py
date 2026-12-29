"""What the platform writes to a member of a store's staff about their own
account: the password reset link, and the notice of a changed second factor.

Both run in the schema of the admin the person was in (``tenant.tasks``),
which decides the language and the name the mail carries, and both read the
account in ``public``. The mail itself is the platform's (``tenant.emails``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django import urls
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.utils import translation
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django_tenants import utils as tenant_utils

from emails import send as email_send
from tenant.credentials import tenant_site_name
from tenant.emails import StaffMfaChanged, StaffPasswordReset
from tenant.enum import StaffMfaChange
from tenant.membership import bound_tenant
lazy from admin.password_reset import StaffPasswordResetForm


def admin_language() -> str:
    """The language of a mail to a member of the staff of the admin this runs
    for: the store's own default locale, or the project's on the platform."""
    tenant = bound_tenant()
    return getattr(tenant, "default_locale", None) or settings.LANGUAGE_CODE


def admin_url(
    name: str,
    *,
    language: str,
    host: str,
    secure: bool,
    urlconf: str,
    **reversing: Any,
) -> str:
    """The absolute address of an admin page, in *language*: the admin's URLs
    carry a language prefix, and the page answers in that language."""
    with translation.override(language):
        path = urls.reverse(f"admin:{name}", urlconf=urlconf, **reversing)
    return f"{'https' if secure else 'http'}://{host}{path}"


def send_password_reset(
    *, email: str, site_name: str, host: str, secure: bool, urlconf: str
) -> int:
    """Mail the link to each staff account on *email* that can sign in to
    this admin; how many went out."""
    language = admin_language()
    # The mail is built under ``public`` (the platform sends it), which
    # knows only the platform's name: the store is named from this schema.
    store_name = tenant_site_name()
    sent = 0
    for user in StaffPasswordResetForm().get_users(email):
        email_send.send_email(
            "platform.staff_password_reset",
            StaffPasswordReset(
                address=user.email,
                language=language,
                reset_url=admin_url(
                    "admin_password_reset_confirm",
                    language=language,
                    host=host,
                    secure=secure,
                    urlconf=urlconf,
                    current_app=site_name,
                    kwargs={
                        "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
                        "token": default_token_generator.make_token(user),
                    },
                ),
                valid_minutes=settings.PASSWORD_RESET_TIMEOUT // 60,
                store_name=store_name,
            ),
        )
        sent += 1
    return sent


def send_mfa_changed(
    *,
    user_id: int,
    change: str,
    changed_at: str,
    host: str,
    secure: bool,
    urlconf: str,
) -> int:
    """Mail the notice to the address the account has now; 0 for an account
    deleted meanwhile."""
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        address = (
            get_user_model()
            .objects.filter(pk=user_id)
            .values_list("email", flat=True)
            .first()
        )
    if address is None:
        return 0
    language = admin_language()
    email_send.send_email(
        "platform.staff_mfa_changed",
        StaffMfaChanged(
            address=address,
            language=language,
            change=StaffMfaChange(change),
            changed_at=datetime.fromisoformat(changed_at),
            reset_url=admin_url(
                "admin_password_reset",
                language=language,
                host=host,
                secure=secure,
                urlconf=urlconf,
            ),
            store_name=tenant_site_name(),
        ),
    )
    return 1
