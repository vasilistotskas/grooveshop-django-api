"""The shape of a dashboard alert, and the alerts more than one page shows.

``admin/dashboard/components/alerts.html`` renders a list of them: on the
store dashboard (``admin.dashboard.store.alerts``) and above a form that
names what an alert is about (the store profile's inbox alerts). It imports
no app but ``emails``, so a model admin can use it without the dashboard's
own imports (orders, accounting).
"""

from __future__ import annotations

from typing import Any

from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _

from emails import inboxes


def alert(
    variant: str,
    icon: str,
    title: Any,
    text: Any = "",
    items: list[Any] | None = None,
    link: tuple[str, Any] | None = None,
) -> dict[str, Any]:
    """One alert: *variant* is ``danger``, ``warning`` or ``info``, *link*
    is ``(href, text)``."""
    return {
        "variant": variant,
        "icon": icon,
        "title": title,
        "text": text,
        "items": items or [],
        "link": {"href": link[0], "text": link[1]} if link else None,
    }


def inbox_alerts(found: list[inboxes.SuppressedInbox]) -> list[dict[str, Any]]:
    """One alert per inbox of the store that its alerts cannot reach
    (``emails.inboxes.suppressed``). The store dashboard and the store
    profile both show these. The platform's operators are told of each
    (``emails.tasks.tell_platform_inbox_suppressed``) and take the address
    off the provider's list, so the store has nothing to lift."""
    return [
        alert(
            "danger",
            "mail_lock",
            _("Your store's alerts are not reaching %(address)s")
            % {"address": inbox.suppression.recipient_masked},
            _(
                "The email provider refuses this address (%(settings)s), so "
                "the alerts for your team sent to it are skipped: "
                "%(skipped)s since %(since)s. The platform has been told and "
                "unblocks the address at the provider; check that the mailbox "
                "exists and accepts mail, or change the address in the store "
                "profile."
            )
            % {
                "settings": ", ".join(str(label) for label in inbox.labels),
                "skipped": inbox.skipped,
                "since": date_format(
                    timezone.localtime(inbox.suppression.created_at)
                ),
            },
        )
        for inbox in found
    ]
