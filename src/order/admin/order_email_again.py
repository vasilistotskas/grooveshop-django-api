"""The order page's "Send an email again": the emails the order makes due,
how the last send of each ended, and one of them sent to the order's address
as it is now.

What is due and whether it goes is ``order.communications.send_again``, which
decides again under the order's row lock when the dialog is answered."""

from __future__ import annotations

import functools
from collections.abc import Callable
from datetime import datetime

from django import forms
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminRadioSelectWidget

from admin.displays import format_dt
from admin.responses import hx_redirect
from emails.status import Status
from order.admin.order_helpers import OrderAdminHelpers
from order.communications.email_claim import ADDRESS_CHANGED, NOT_DUE, SENT
from order.communications.send_again import (
    DueEmail,
    NotSentAgain,
    choice_of,
    email_title,
    emails_due,
    send_again,
    why_none,
)
from order.models.order import Order

#: How the last send of an email ended, in words.
_ENDED: dict[str, StrOrPromise] = {
    Status.QUEUED: _("Left on %(when)s for %(to)s."),
    Status.SENT: _("Sent on %(when)s to %(to)s."),
    Status.DELIVERED: _("Sent on %(when)s to %(to)s, and delivered."),
    Status.DELAYED: _("Sent on %(when)s to %(to)s, but not delivered yet."),
    Status.BOUNCED: _(
        "Sent on %(when)s to %(to)s, and came back: it did not arrive."
    ),
    Status.COMPLAINED: _(
        "Sent on %(when)s to %(to)s, and delivered. The customer marked it "
        "as spam."
    ),
    Status.PROVIDER_SUPPRESSED: _(
        "Not sent on %(when)s: %(to)s does not take email."
    ),
    Status.FAILED: _("Could not be sent on %(when)s to %(to)s."),
    Status.SKIPPED_SUPPRESSED: _(
        "Not sent on %(when)s: %(to)s does not take email."
    ),
    Status.SKIPPED_NO_RECIPIENT: _(
        "Not sent on %(when)s: the order had no address then."
    ),
    Status.SKIPPED_FEATURE_OFF: _(
        "Not sent on %(when)s: your store had this email turned off."
    ),
    Status.SKIPPED_SWITCHED_OFF: _(
        "Not sent on %(when)s: your store had this email turned off."
    ),
    ADDRESS_CHANGED: _(
        "Not sent on %(when)s: the order's address changed after it was asked "
        "for. If the address is right now, send it again."
    ),
    NOT_DUE: _(
        "Not sent on %(when)s: the order had changed and no longer called for "
        "it."
    ),
}


def how_it_went(each: DueEmail) -> StrOrPromise:
    """What staff read of an email before they send it again."""
    if each.being_sent:
        return _("On its way out now.")
    if each.abandoned:
        return _("There is no record that it went out.")
    if each.last is not None:
        return _ENDED[each.last.status] % {
            "when": format_dt(each.last.at),
            "to": each.last.to,
        }
    if each.state is SENT:
        return _(
            "It was sent earlier, or your store had it turned off then: there "
            "is no record here of when and where to."
        )
    return _("Not sent yet.")


def history_line(value: dict[str, str], at: datetime) -> StrOrPromise:
    """What a note about an email (``NOTE_OF_EMAIL``) says, in the language of
    whoever reads the page."""
    email = email_title(value["type"], value["about"])
    if "by" in value:
        return _(
            "%(staff)s asked for the email “%(email)s” to be sent again, to "
            "%(to)s."
        ) % {"staff": value["by"], "email": email, "to": value["to"]}
    return _("“%(email)s”: %(how)s") % {
        "email": email,
        "how": _ENDED[value["status"]]
        % {"when": format_dt(at), "to": value["to"]},
    }


class EmailChoice(UnfoldAdminRadioSelectWidget):
    """One email per line: its name, and under it how it went. Unfold's own
    option cuts what does not fit on one line."""

    option_template_name = "admin/order/email_again_option.html"


class SendEmailAgainForm(BaseDialogForm):
    """Which email. A choice carries the email as the dialog showed it
    (``choice_of``), so one whose address or last send changed since is not
    among the choices any more, and the dialog shows what is."""

    email = forms.ChoiceField(
        label=_("Which email?"),
        widget=EmailChoice,
        error_messages={
            "required": _("Choose an email."),
            "invalid_choice": _(
                "Nothing was sent: this changed since you opened it. Look at "
                "the emails as they are now and choose again."
            ),
        },
    )

    form_before_template = "admin/order/email_again.html"

    def __init__(self, request, object_id=None, *args, **kwargs):
        # Ids of its own: the order's page behind the dialog has an "email".
        super().__init__(
            request, object_id, *args, auto_id="again_%s", **kwargs
        )
        self.order = get_object_or_404(
            Order.objects.select_related("pay_way"), pk=object_id
        )
        field = self.fields["email"]
        assert isinstance(field, forms.ChoiceField)
        choices = [
            (choice_of(self.order, each), f"{each.title}\n{how_it_went(each)}")
            for each in emails_due(self.order)
        ]
        field.choices = choices
        if len(choices) == 1:
            field.initial = choices[0][0]

    def get_before_template_context(self, request, object_id=None):
        return {"order": self.order}


def unless_none(view: Callable[..., HttpResponse]):
    """Over ``@action``: an order with no email to send, or none that can
    arrive, gets why, in place of the dialog."""

    @functools.wraps(view)
    def opened(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if request.method != "GET" or not self.has_change_permission(request):
            return view(self, request, *args, **kwargs)
        order = get_object_or_404(
            Order.objects.select_related("pay_way"), pk=kwargs["object_id"]
        )
        why = why_none(order, emails_due(order))
        if why is None:
            return view(self, request, *args, **kwargs)
        return render(
            request,
            "admin/order/step_does_not_fit.html",
            {"why": why, "order_url": self._order_change_url(order.pk)},
        )

    return opened


class OrderEmailAgainMixin(OrderAdminHelpers):
    """The button that sends one of the order's emails again."""

    @unless_none
    @action(
        description=_("Send an email again"),
        icon="forward_to_inbox",
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Send an email again"),
            form_class=SendEmailAgainForm,
            form_submit_text=_("Send again"),
        ),
    )
    def send_email_again(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        staff = request.user
        assert staff.is_authenticated
        try:
            order, sent = send_again(
                form.order.pk, form.cleaned_data["email"], by=staff.email
            )
        except NotSentAgain as why:
            self.message_user(request, str(why), messages.WARNING)
        else:
            self.log_change(
                request, order, f"Asked for the email {sent.type_key} again"
            )
            self.message_user(
                request,
                _(
                    "“%(email)s” is on its way to %(to)s. Open “Send an email "
                    "again” in a while to see how it went."
                )
                % {"email": sent.title, "to": order.email},
                messages.SUCCESS,
            )
        return hx_redirect(self._order_change_url(form.order.pk))
