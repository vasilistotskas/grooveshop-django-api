"""A staff member at the account menu's "Two-step verification" page, for the
tests that walk its steps in a browser (``admin.staff_mfa_page``). Compute
codes while ``tests.utils.totp.frozen_totp_clock`` holds the clock."""

from __future__ import annotations

from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.test import Client
from django.urls import reverse

from admin.staff_mfa import Step
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.totp import totp_code
from user.factories.account import UserAccountFactory

PASSWORD = "S3cure-passw0rd!"


class Person:
    """A staff account with an authenticator app."""

    def __init__(self, **kwargs):
        kwargs.setdefault("is_superuser", True)
        self.user = UserAccountFactory(num_addresses=0, is_staff=True, **kwargs)
        self.user.set_password(PASSWORD)
        self.user.save()
        self.secret = generate_totp_secret()
        TOTP.activate(self.user, self.secret)
        self.codes = RecoveryCodes.activate(self.user).generate_codes()

    def browser(self) -> Client:
        client = Client()
        self.user.refresh_from_db()
        client.force_login(self.user, backend=PLATFORM_STAFF_BACKEND_PATH)
        return client

    def rows(self) -> dict[str, Authenticator]:
        return {
            row.type: row
            for row in Authenticator.objects.filter(user_id=self.user.pk)
        }

    def app_secret(self) -> str:
        return totp_auth.decrypt(self.rows()["totp"].data["secret"])

    def unused_codes(self) -> list[str]:
        return self.rows()["recovery_codes"].wrap().get_unused_codes()


def page_url() -> str:
    return reverse("admin:two_step_verification")


def post_step(client, step, **data):
    """Post one step; the page the redirect leads to, or the refused one."""
    return client.post(page_url(), {"step_posted": step, **data}, follow=True)


def prove(client, code, action="connect"):
    return post_step(client, "code", action=action, otp_code=code)


def form_of(response):
    return response.context["form"]


def new_app(client, code):
    """Prove with *code* and return the secret of the app to connect."""
    form = form_of(prove(client, code))
    assert form.step is Step.ENROL, form.errors
    return form.enrolment.secret


def connect_app(client, code) -> tuple[str, tuple[str, ...]]:
    secret = new_app(client, code)
    form = form_of(post_step(client, "enrol", otp_code=totp_code(secret)))
    assert form.step is Step.RECOVERY, form.errors
    return secret, form.recovery_codes
