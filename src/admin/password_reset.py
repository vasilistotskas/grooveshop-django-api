"""The admin's "forgot password" flow, for platform staff.

Staff sign in to every admin through ``PlatformAdminAuthenticationForm``,
which checks the password of a PUBLIC-schema ``UserAccount``
(``PlatformStaffBackend``). allauth's reset flow belongs to the
shopper's login and is not involved: the admin login never reads an
allauth session, and a staff member's password is a Django password on
that row. So the flow is Django's own ``PasswordResetView`` /
``PasswordResetConfirmView``, mounted on both admin sites
(``StaffPasswordResetMixin``), with four differences:

- **The public schema.** The page runs under the schema the host
  resolved: on a store host that is the store, whose ``UserAccount`` rows
  are SHOPPERS. Every lookup and the save of the new password therefore
  run in public (``PlatformPasswordChangeForm`` does the same).
- **Who may ask.** Only a staff identity that can sign in on this host: a
  superuser, or a staff member with a staff role in this store. The
  platform host serves superusers alone.
- **No enumeration.** The form answers the same page whether or not the
  address matches. The request never looks the address up: it queues one
  task per accepted request, and the task finds the account, so a match
  is not slower either. Budgets per client address and per target
  address (``settings.STAFF_PASSWORD_RESET``) fail closed when the cache
  is down (503, the rule beside ``core.cache_backend.STRICT_KEY_PREFIXES``),
  because the form makes us mail an address the caller chose.
- **MFA is not bypassed.** The reset sets a password and nothing else: it
  does not log the user in (``post_reset_login`` stays off) and leaves
  their authenticators alone, so the person still passes the
  code step of the admin login (``admin.staff_mfa``) next time. A reset
  also ends the staff API tokens the old password could have minted.

The link points at the host the request came in on, which the tenant
middleware has already matched to one of the store's own domains.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from django.conf import settings
from django.contrib.admin import AdminSite
from django.contrib.auth.forms import PasswordResetForm, SetPasswordForm
from django.contrib.auth.views import (
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.core.cache import cache
from django.db import connection, transaction
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import path, reverse
from django.utils.translation import gettext_lazy as _
from django.views.generic.base import ContextMixin
from django_tenants.utils import get_public_schema_name, schema_context
from unfold.widgets import (
    UnfoldAdminEmailInputWidget,
    UnfoldAdminPasswordWidget,
)

from core.cache_backend import REDIS_UNAVAILABLE
from core.client_ip import client_ip_or_peer, rate_limit_network
from tenant import staff_login_limits
from tenant.celery import dispatch_on_commit
from tenant.membership import get_current_tenant, get_membership
from tenant.models import PlatformStaffToken
from tenant.tasks import send_staff_password_reset_email

logger = logging.getLogger(__name__)

#: Keys under ``strict:`` are never served from a failing cache (see
#: ``core.cache_backend``); a lost counter would lift the budget.
_BUDGET_KEY = "strict:staff_password_reset:{scope}:{schema}:{digest}"


def can_reset_here(user) -> bool:
    """Whether *user* could sign in to the admin this request reached."""
    if not (user.is_active and user.is_staff and user.has_usable_password()):
        return False
    if user.is_superuser:
        return True
    tenant = get_current_tenant()
    if tenant is None:
        # The platform host admits superusers only.
        return False
    membership = get_membership(user, tenant)
    return membership is not None and membership.is_tenant_staff


def _over_budget(scope: str, identity: str, limit: int) -> bool:
    """Count one request against *identity*'s budget; True once spent.

    Raises ``REDIS_UNAVAILABLE`` when the cache cannot count, which the
    view answers with 503: the budget fails closed.
    """
    key = _BUDGET_KEY.format(
        scope=scope,
        schema=getattr(connection, "schema_name", "public"),
        digest=hashlib.sha256(identity.encode()).hexdigest(),
    )
    window = settings.STAFF_PASSWORD_RESET["WINDOW_SECONDS"]
    return cache.count_in_window(key, window) > limit


class StaffPasswordResetForm(PasswordResetForm):
    """Django's form, looking in the public schema.

    ``save`` is not used: it would look the address up and send the mail
    inside the request. The view queues
    ``tenant.tasks.send_staff_password_reset_email`` instead, which asks
    this form for the users.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Unfold's widget: Django's bare input has no border under Unfold's
        # CSS, which made the field invisible.
        self.fields["email"].widget = UnfoldAdminEmailInputWidget(
            attrs={"autocomplete": "email", "autofocus": True}
        )

    def get_users(self, email):
        with schema_context(get_public_schema_name()):
            users = list(super().get_users(email))
        return (user for user in users if can_reset_here(user))


class StaffSetPasswordForm(SetPasswordForm):
    """Saves the new password to the public row, and ends the old one's API
    tokens."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Unfold's widgets, for the same reason as the reset form's email.
        for name in ("new_password1", "new_password2"):
            self.fields[name].widget = UnfoldAdminPasswordWidget(
                attrs={"autocomplete": "new-password"}
            )

    def save(self, commit=True):
        if commit:
            # Whoever proves the mailbox may sign in again at once: attempts
            # against the old password no longer count. First, so a cache
            # that cannot be written fails the reset before anything changes.
            staff_login_limits.clear_account(self.user.email)
        with schema_context(get_public_schema_name()), transaction.atomic():
            user = super().save(commit)
            if commit:
                PlatformStaffToken.objects.filter(user=user).delete()
        return user


class _SiteContextMixin(ContextMixin):
    """The admin site's own context (title, branding) on its login-style
    pages, and its URL namespace for ``reverse``."""

    admin_site: Any = None
    request: HttpRequest

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.admin_site.each_context(self.request))
        context["admin_login_url"] = self._url("login")
        context["password_reset_url"] = self._url("admin_password_reset")
        return context

    def _url(self, name: str, **kwargs: Any) -> str:
        return reverse(
            f"admin:{name}", kwargs=kwargs, current_app=self.admin_site.name
        )


class StaffPasswordResetView(_SiteContextMixin, PasswordResetView):
    form_class = StaffPasswordResetForm
    template_name = "admin/password_reset/form.html"
    title = _("Reset your password")

    def get_success_url(self):
        return self._url("admin_password_reset_done")

    def post(self, request, *args, **kwargs):
        budget = settings.STAFF_PASSWORD_RESET
        try:
            network = rate_limit_network(client_ip_or_peer(request))
            if _over_budget("ip", network, budget["PER_IP"]):
                return self._refuse(
                    _("Too many requests. Try again in a while."), 429
                )
            return super().post(request, *args, **kwargs)
        except REDIS_UNAVAILABLE:
            logger.exception("Staff password reset budget unavailable")
            return self._refuse(
                _(
                    "Password reset is temporarily unavailable. "
                    "Try again shortly."
                ),
                503,
            )

    def _refuse(self, message, status: int) -> HttpResponse:
        form = self.get_form()
        form.add_error(None, message)
        return self.render_to_response(
            self.get_context_data(form=form), status=status
        )

    def form_valid(self, form) -> HttpResponse:
        email = form.cleaned_data["email"].strip().lower()
        if not _over_budget(
            "email", email, settings.STAFF_PASSWORD_RESET["PER_EMAIL"]
        ):
            dispatch_on_commit(
                send_staff_password_reset_email,
                kwargs={
                    "email": email,
                    "host": self.request.get_host(),
                    "secure": self.request.is_secure(),
                    "site_name": self.admin_site.name,
                    "urlconf": getattr(self.request, "urlconf", None)
                    or settings.ROOT_URLCONF,
                },
            )
        # The same answer whether or not the address is an account.
        return HttpResponseRedirect(self.get_success_url())


class StaffPasswordResetDoneView(_SiteContextMixin, PasswordResetDoneView):
    template_name = "admin/password_reset/done.html"
    title = _("Check your email")


class StaffPasswordResetConfirmView(
    _SiteContextMixin, PasswordResetConfirmView
):
    form_class = StaffSetPasswordForm
    template_name = "admin/password_reset/confirm.html"
    title = _("Choose a new password")
    # A reset proves the mailbox, not the second factor: the user signs in
    # afterwards, through the login form that asks for the code.
    post_reset_login = False

    def get_success_url(self):
        return self._url("admin_password_reset_complete")

    def get_user(self, uidb64):
        with schema_context(get_public_schema_name()):
            user = super().get_user(uidb64)
        if user is None or not can_reset_here(user):
            return None
        return user


class StaffPasswordResetCompleteView(
    _SiteContextMixin, PasswordResetCompleteView
):
    template_name = "admin/password_reset/complete.html"
    title = _("Password changed")


class StaffPasswordResetMixin(AdminSite):
    """Mounts the flow on an admin site, ahead of the site's catch-all."""

    def get_urls(self):
        site = {"admin_site": self}
        return [
            path(
                "password_reset/",
                StaffPasswordResetView.as_view(**site),
                name="admin_password_reset",
            ),
            path(
                "password_reset/done/",
                StaffPasswordResetDoneView.as_view(**site),
                name="admin_password_reset_done",
            ),
            path(
                "reset/<uidb64>/<token>/",
                StaffPasswordResetConfirmView.as_view(**site),
                name="admin_password_reset_confirm",
            ),
            path(
                "reset/done/",
                StaffPasswordResetCompleteView.as_view(**site),
                name="admin_password_reset_complete",
            ),
            *super().get_urls(),
        ]
