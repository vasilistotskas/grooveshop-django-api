"""The store profile's "Send a test to the alert addresses" (django#1130).

A detail action on the store's own profile, offered to whoever may change
it while one of the addresses its alerts go to has no hold for every email
(``emails.inboxes.unheld``): once the platform took a suppressed address
off the provider's list, or after the store set a new one. It spends one of
the staff member's test sends of the hour (``emails.testsend.spend``) and
sends ``team.inbox_check`` to each such address (``emails.inbox_check``).
There is no store-facing way to lift a hold: the platform's operators are
told of each and remove it at the provider (``emails.inboxes``).
"""

from __future__ import annotations

from django import db, urls
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from django_tenants.utils import get_public_schema_name
from unfold.dataclasses import ActionDialog
from unfold.decorators import action

from admin.responses import hx_redirect
from emails import inbox_check, inboxes, testsend
from tenant.membership import bound_tenant

Outcome = inbox_check.Outcome

#: What the staff member is told about each address, by outcome.
_MESSAGES = {
    Outcome.SENT: (
        messages.SUCCESS,
        _(
            "A test email was sent to %(address)s. If it does not arrive, "
            "check the mailbox's spam folder and the email log."
        ),
    ),
    Outcome.HELD: (
        messages.WARNING,
        _(
            "%(address)s was suppressed meanwhile, so no test was sent. The "
            "platform has been told."
        ),
    ),
    Outcome.REFUSED: (
        messages.ERROR,
        _(
            "The mail server refused %(address)s, so it is suppressed now and "
            "the platform has been told. The email log has the reason."
        ),
    ),
    Outcome.SENDING_SETUP: (
        messages.ERROR,
        _(
            "The test to %(address)s was not sent: the platform's email "
            "service refused its own sending setup, which says nothing about "
            "the address. Contact support."
        ),
    ),
    Outcome.FAILED: (
        messages.WARNING,
        _(
            "The test to %(address)s could not be sent. The email log has "
            "the reason; try again later."
        ),
    ),
}


class InboxTestMixin:
    """The store profile's test of its alert addresses."""

    def has_send_inbox_test_permission(
        self, request: HttpRequest, object_id=None
    ) -> bool:
        """On the store's own admin only (the holds are in its schema), to
        whoever may change its profile, while an address is unheld."""
        tenant = bound_tenant()
        if (
            tenant is None
            or db.connection.schema_name == get_public_schema_name()
            or not request.user.has_perm("tenant.change_tenant")
        ):
            return False
        if object_id is None:
            return True
        return str(tenant.pk) == str(object_id) and bool(inboxes.unheld(tenant))

    @action(
        description=_("Send a test to the alert addresses"),
        permissions=["send_inbox_test"],
        icon="forward_to_inbox",
        dialog=ActionDialog(
            title=_("Send a test to your alert addresses"),
            description=_(
                "Sends a test email to each address your store's alerts go "
                "to that is not suppressed, through the same path as your "
                "alerts. If the mail server refuses an address, it is "
                "suppressed and the platform is told. It counts as one of "
                "your test emails for the hour."
            ),
        ),
    )
    def send_inbox_test(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        back = hx_redirect(
            urls.reverse("admin:tenant_tenant_change", args=[object_id])
        )
        tenant = bound_tenant()
        if tenant is None:
            return back
        try:
            testsend.spend(request.user)
        except testsend.Throttled:
            messages.error(
                request,
                _(
                    "You have used all your test emails for this hour. "
                    "Try again later."
                ),
            )
            return back
        for inbox in inboxes.unheld(tenant):
            level, text = _MESSAGES[inbox_check.send(request.user, inbox)]
            messages.add_message(
                request, level, text % {"address": inbox.masked}
            )
        return back
