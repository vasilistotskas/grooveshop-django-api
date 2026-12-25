"""Views where a mailed code is entered, counted over a day
(``user.code_attempts``): the headless API's and allauth's pages."""

from __future__ import annotations

from typing import Any

from allauth.account.adapter import get_adapter
from allauth.headless.base.views import APIView
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.views.generic.edit import FormView
from rest_framework import status

from user.code_attempts import CodeAttempts


class CountedCodeMixin(APIView):
    """``self.process`` is allauth's pending code by the time input is read."""

    code_purpose: str
    process: Any

    def _attempts(self) -> CodeAttempts:
        return CodeAttempts(self.code_purpose, self.process.state["email"])

    def handle_input(self, data):
        attempts = self._attempts()
        if not attempts.take():
            return attempts.response(self.request)
        refusal = super().handle_input(data)
        if refusal is None:
            attempts.give_back()
        return refusal


class CountedCodePageMixin(FormView):
    code_purpose: str
    _process: Any
    _action: str

    def _attempts(self) -> CodeAttempts:
        return CodeAttempts(self.code_purpose, self._process.state["email"])

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        attempts = self._attempts()
        if self._action == "verify":
            refused = not attempts.take()
        else:
            refused = self._action == "resend" and attempts.used_up()
        if refused:
            return self._used_up(attempts)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form) -> HttpResponse:
        if self._action == "verify":
            self._attempts().give_back()
        return super().form_valid(form)

    def _used_up(self, attempts: CodeAttempts) -> HttpResponse:
        """The page again, with an empty form: what was entered is not looked
        at."""
        get_adapter().add_message(
            self.request, messages.ERROR, message=str(attempts.text)
        )
        self._action = "verify"
        kwargs = self.get_form_kwargs()
        for entered in ("data", "files"):
            kwargs.pop(entered, None)
        return self.render_to_response(
            self.get_context_data(form=self.get_form_class()(**kwargs)),
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
