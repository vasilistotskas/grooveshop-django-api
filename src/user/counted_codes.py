"""Views where a mailed code is entered, counted over a day
(``user.code_attempts``): the headless API's and allauth's pages. An empty
entry, or a right code for an address somebody else registered in the
meantime, is not a wrong attempt, for the day's count or for allauth's of
the code."""

from __future__ import annotations

from typing import Any

from allauth.account.adapter import get_adapter
from allauth.headless.base.views import APIView
from allauth.headless.internal.restkit import inputs
from allauth.headless.internal.restkit.response import ErrorResponse
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.views.generic.edit import FormView
from rest_framework import status

from user.code_attempts import CodeAttempts

#: Validation error codes on the code field that are not a wrong code.
_NOT_A_WRONG_CODE = ("required", "email_taken")


def _not_a_wrong_code(form_or_input: Any, field: str) -> bool:
    return any(
        form_or_input.has_error(field, code) for code in _NOT_A_WRONG_CODE
    )


class CountedCodeMixin(APIView):
    """``self.process`` is allauth's pending code by the time input is read."""

    code_purpose: str
    code_field = "code"
    process: Any
    _taken: CodeAttempts | None = None

    def _attempts(self) -> CodeAttempts:
        return CodeAttempts(self.code_purpose, self.process.state["email"])

    def handle_input(self, data):
        attempts = self._attempts()
        if not attempts.take():
            return attempts.response(self.request)
        self._taken = attempts
        refusal = super().handle_input(data)
        if refusal is None:
            attempts.give_back()
        return refusal

    def handle_invalid_input(
        self,
        input: inputs.Input,  # noqa: A002
    ) -> ErrorResponse:
        if _not_a_wrong_code(input, self.code_field):
            assert self._taken is not None
            self._taken.give_back()
            return APIView.handle_invalid_input(self, input)
        return super().handle_invalid_input(input)


class CountedCodePageMixin(FormView):
    code_purpose: str
    _process: Any
    _action: str
    _taken: CodeAttempts | None = None

    def _attempts(self) -> CodeAttempts:
        return CodeAttempts(self.code_purpose, self._process.state["email"])

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        attempts = self._attempts()
        if self._action == "verify":
            refused = not attempts.take()
            self._taken = attempts
        else:
            refused = self._action == "resend" and attempts.used_up()
        if refused:
            return self._used_up(attempts)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form) -> HttpResponse:
        if self._action == "verify":
            assert self._taken is not None
            self._taken.give_back()
        return super().form_valid(form)

    def form_invalid(self, form) -> HttpResponse:
        if self._action == "verify" and _not_a_wrong_code(form, "code"):
            assert self._taken is not None
            self._taken.give_back()
            return FormView.form_invalid(self, form)
        return super().form_invalid(form)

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
