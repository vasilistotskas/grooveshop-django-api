"""The "Two-step verification" page: a signed-in staff member connects
another authenticator app, or makes new recovery codes, themselves.

One page on both admin sites (``StaffMfaMixin``), in the account menu beside
"Change password". It shows when the app was connected and how many recovery
codes are left, and starts one of two changes. Each asks for a code first and
then goes through the steps of ``admin.staff_mfa``, the sign-in's own:

- **Another app**: a code of the app or a recovery code, then the ``enrol``
  step. The old app and codes stop when the new app has shown its first code;
  leaving before that changes nothing.
- **New recovery codes**: a code of the app, then ``new_codes``, which makes
  them.

Both end at the ``recovery`` step, which shows the codes until the person says
they kept them (or the time runs out).

**Two at once.** The proof is what gives the session a new key, and the change
comes in a later request that keeps the key. So of two submits of the same
change (a double click, a second tab) both carry a cookie that is still good:
each holds the account's row and then the session's, the first makes the
change and saves the session in the same transaction, and the second finds the
session already at the ``recovery`` step and shows the same codes. Another
browser's proof is spent by then (``Pending.stands_for``), and after a new app
its session has ended.

The proof itself cannot be answered like that: a second submit that arrives
after the first one's commit carries the old key, and the only way to know it
would be to remember which key replaced it, which is what the new key keeps
from a copy of the cookie. So the page sends each form once
(``admin/js/staff_login.js``).

Every answer to a change is a redirect, so a reload repeats nothing, and a GET
never changes the account.
"""

from __future__ import annotations

from typing import Any

from django import forms, urls
from django.contrib import messages
from django.contrib.admin import AdminSite
from django.contrib.auth import HASH_SESSION_KEY
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import path
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import TemplateView
from unfold.views import UnfoldSiteViewMixin

from admin import staff_mfa
from admin.forms import SecondFactorForm
from admin.staff_mfa import Step
from core.session_store import SessionStore

URL_NAME = "two_step_verification"


class StaffMfaChangeForm(SecondFactorForm):
    """One step of a change by the signed-in *user*. ``step`` is ``code``
    while nothing is in progress: the page then shows one form per action."""

    CONNECT = "connect"
    NEW_CODES = "codes"
    #: The name of the button that leaves a change half-way.
    CANCEL_FIELD = "cancel"

    step_posted = forms.ChoiceField(
        choices=[
            (step.value, step.value)
            for step in Step
            if step is not Step.PASSWORD
        ],
        widget=forms.HiddenInput,
    )
    action = forms.ChoiceField(
        choices=[(CONNECT, CONNECT), (NEW_CODES, NEW_CODES)],
        required=False,
        widget=forms.HiddenInput,
    )

    def __init__(
        self, request: HttpRequest, *args: Any, user: Any, **kwargs: Any
    ) -> None:
        action = kwargs.pop("action", None)
        if action is not None:
            kwargs["auto_id"] = f"id_{action}_%s"
        super().__init__(*args, **kwargs)
        self.request = request
        self.user = user
        #: The recovery codes were kept: the change is over.
        self.finished = False
        self.pending = self._in_progress()
        self.step = self.pending.step if self.pending else Step.CODE
        code = self.fields["otp_code"]
        code.required = not self.is_bound or self.data.get("step_posted") in (
            Step.CODE,
            Step.ENROL,
        )
        if self.step is Step.CODE:
            # Two of them on one page.
            code.widget.attrs.pop("autofocus", None)
        if action == self.NEW_CODES:
            code.label = _("Code from your authenticator app")

    def _in_progress(self) -> staff_mfa.Pending | None:
        pending = staff_mfa.get_pending(
            self.request, staff_mfa.CHANGE_SESSION_KEY
        )
        if pending is None or not pending.stands_for(self.user):
            return None
        if (
            pending.step is Step.ENROL
            and staff_mfa.ENROLMENT_SESSION_KEY not in self.request.session
        ):
            return None
        return pending

    def _user_in_progress(self) -> Any | None:
        return self.user if self.pending else None

    def _expired(self) -> forms.ValidationError:
        staff_mfa.clear_pending(self.request, staff_mfa.CHANGE_SESSION_KEY)
        self.pending = None
        self.step = Step.CODE
        return forms.ValidationError(
            _(
                "This took too long, or your sign-in changed meanwhile. "
                "Nothing was changed here: start again."
            ),
            code="mfa_change_expired",
        )

    def clean(self) -> dict[str, Any]:
        posted = self.cleaned_data.get("step_posted")
        if posted is None or self.errors:
            return self.cleaned_data
        if posted != self.step:
            if self.pending is None and posted in (Step.ENROL, Step.NEW_CODES):
                raise self._expired()
            # Answered already, by another submit of the same page or in
            # another tab: the page shows where the change is.
            return self.cleaned_data
        with self._refusals_as_errors():
            self._answer()
        return self.cleaned_data

    def _answer(self) -> None:
        match self.step:
            case Step.CODE:
                self._prove()
            case Step.ENROL:
                self._connect_app(self.user)
                # This session goes on; the others end with the old hash. Its
                # key stays (see "Two at once" above): it is as new as the
                # proof.
                self.request.session[HASH_SESSION_KEY] = (
                    self.user.get_session_auth_hash()
                )
            case Step.NEW_CODES:
                self._show_recovery_codes(
                    self.user,
                    staff_mfa.make_recovery_codes(self.request, self.user),
                )
            case Step.RECOVERY:
                staff_mfa.clear_pending(
                    self.request, staff_mfa.CHANGE_SESSION_KEY
                )
                self.finished = True

    def _prove(self) -> None:
        code = self.cleaned_data["otp_code"]
        match self.cleaned_data["action"]:
            case self.CONNECT:
                staff_mfa.verify_second_factor(self.user, code)
                staff_mfa.begin_change(self.request, self.user, Step.ENROL)
                staff_mfa.begin_enrolment(self.request, self.user)
            case self.NEW_CODES:
                staff_mfa.verify_app_code(self.user, code)
                staff_mfa.begin_change(self.request, self.user, Step.NEW_CODES)
            case _:
                raise forms.ValidationError(
                    _("Choose what to change."), code="required"
                )


@method_decorator(sensitive_post_parameters(), name="dispatch")
class StaffMfaView(UnfoldSiteViewMixin, TemplateView):
    template_name = "admin/two_step_verification.html"
    title = _("Two-step verification")
    # ``AdminSite.admin_view`` admits the site's own staff, signed in with
    # ``PlatformStaffBackend``; nobody needs a permission for their own app.
    permission_required = ()

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        form = kwargs.get("form") or self._form()
        context["form"] = form
        context["overview"] = staff_mfa.overview(self.request.user)
        if form.step is Step.CODE:
            context["connect_form"], context["codes_form"] = (
                form
                if form.is_bound and form.data.get("action") == action
                else self._form(action=action)
                for action in (form.CONNECT, form.NEW_CODES)
            )
        return context

    def post(self, request: HttpRequest) -> HttpResponse:
        here = HttpResponseRedirect(
            urls.reverse(f"admin:{URL_NAME}", current_app=self._site_name())
        )
        session = request.session
        assert isinstance(session, SessionStore)
        with transaction.atomic():
            # The account first, then the session: always in this order. A
            # session that ended, or that has moved to a new key, answers
            # nothing here; the redirect comes back with the cookie the
            # browser has by then.
            if not (
                staff_mfa.hold_account(request.user) and session.hold_row()
            ):
                return here
            if StaffMfaChangeForm.CANCEL_FIELD in request.POST:
                staff_mfa.clear_pending(request, staff_mfa.CHANGE_SESSION_KEY)
                session.save()
                return here
            form = self._form(
                data=request.POST, action=request.POST.get("action") or None
            )
            answered = form.is_valid()
            # With the change, not after it, as above: what waits for the
            # account's row reads this session next.
            session.save()
        if not answered:
            return self.render_to_response(self.get_context_data(form=form))
        if form.finished:
            messages.success(
                request, _("Done. Keep the recovery codes somewhere safe.")
            )
        return here

    def _site_name(self) -> str:
        assert self.admin_site is not None
        return self.admin_site.name

    def _form(self, **kwargs: Any) -> StaffMfaChangeForm:
        return StaffMfaChangeForm(
            self.request, user=self.request.user, **kwargs
        )


class StaffMfaMixin(AdminSite):
    """Mounts the page on an admin site, ahead of the site's catch-all."""

    def get_urls(self):
        return [
            path(
                "two-step-verification/",
                self.admin_view(StaffMfaView.as_view(admin_site=self)),
                name=URL_NAME,
            ),
            *super().get_urls(),
        ]
