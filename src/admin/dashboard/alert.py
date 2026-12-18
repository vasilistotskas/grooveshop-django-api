"""The shape of a dashboard alert, and the alerts more than one page shows.

``admin/dashboard/components/alerts.html`` renders a list of them: on the
store dashboard (``admin.dashboard.store.alerts``) and above a form that
names what an alert is about (the store profile's inbox alerts). It imports
no app but ``emails``, so a model admin can use it without the dashboard's
own imports (orders, accounting).
"""

from __future__ import annotations

from collections.abc import Callable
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


def inbox_alerts(
    found: list[inboxes.SuppressedInbox], row_url: Callable[[Any], str]
) -> list[dict[str, Any]]:
    """One alert per inbox of the store that its alerts cannot reach
    (``emails.inboxes.suppressed``), linked to the row's page where it is
    lifted; ``row_url(pk)`` builds that link on the site in use. The store
    dashboard and the store profile both show these."""
    return [
        alert(
            "danger",
            "mail_lock",
            _("Your store's alerts are not reaching %(address)s")
            % {"address": inbox.suppression.recipient_masked},
            _(
                "The email provider refuses this address (%(settings)s), so "
                "the alerts for your team sent to it are skipped: "
                "%(skipped)s since %(since)s. Check that the mailbox accepts "
                "mail, then lift it and send it a test."
            )
            % {
                "settings": ", ".join(str(label) for label in inbox.labels),
                "skipped": inbox.skipped,
                "since": date_format(
                    timezone.localtime(inbox.suppression.created_at)
                ),
            },
            link=(row_url(inbox.suppression.pk), _("Lift and test")),
        )
        for inbox in found
    ]
