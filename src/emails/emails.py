"""The pipeline's own mail to a store: about its inboxes.

``team.inbox_suppressed`` tells the store's owners, at their own account
addresses, that an address the store's alerts go to is suppressed
(``emails.inboxes``). It is required: a store cannot switch off being told
that its alerts are lost. The platform operators' notice about the same
hold is the platform's own mail (``tenant.emails``).

``emails.EmailsConfig`` imports this module at boot, as every app's.
"""

from __future__ import annotations

from typing import Any

from django import urls
from django.utils import formats, timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from core.utils.tenant_urls import get_tenant_api_base_url
from emails import inboxes
from emails.inboxes import SuppressedInbox
from emails.models import EmailSuppression
from emails.registry import registry
from emails.types import Audience, EmailType, Kind, RenderEnv
from tenant.credentials import tenant_site_name

TEMPLATE_DIR = "emails/team"

SUPPRESSED_KEY = "team.inbox_suppressed"

#: The preview's row: unsaved, so nothing is read.
_SAMPLE_SUPPRESSION_ID = 1


def _suppressed_context(
    inbox: SuppressedInbox, env: RenderEnv
) -> dict[str, Any]:
    suppression = inbox.suppression
    return {
        "site": tenant_site_name(),
        "address": inbox.masked,
        "settings": ", ".join(str(label) for label in inbox.labels),
        "since": formats.date_format(
            timezone.localtime(suppression.created_at), "DATE_FORMAT"
        ),
        "reason": suppression.get_reason_display(),
        "skipped": inbox.skipped,
        "admin_url": get_tenant_api_base_url()
        + urls.reverse(
            "admin:emails_emailsuppression_change", args=[suppression.pk]
        ),
    }


def _sample(env: RenderEnv) -> SuppressedInbox:
    return SuppressedInbox(
        suppression=EmailSuppression(
            pk=_SAMPLE_SUPPRESSION_ID,
            address_hash="",
            recipient_masked="o***@a***.example",
            reason=EmailSuppression.Reason.PROVIDER,
            scope=EmailSuppression.Scope.ALL,
            created_at=timezone.now(),
        ),
        address="orders@acme.example",
        fields=("contact_email",),
        skipped=3,
    )


registry.register(
    EmailType(
        key=SUPPRESSED_KEY,
        title=_("Your alerts are not reaching an address"),
        description=_(
            "Tells the store's owners, at their own account addresses, that "
            "an address the store's alerts go to is on the suppression list "
            "and that those alerts are not being sent."
        ),
        area="team",
        audience=Audience.STORE_STAFF,
        kind=Kind.TRANSACTIONAL,
        required=True,
        templates=f"{TEMPLATE_DIR}/inbox_suppressed",
        subject=gettext_noop(
            "[{site}] Your store's alerts are not reaching {address}"
        ),
        build_context=_suppressed_context,
        sample=_sample,
        recipients=inboxes.owners,
    )
)
