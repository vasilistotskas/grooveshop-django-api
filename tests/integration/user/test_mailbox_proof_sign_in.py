"""The sign-in that proves an address, and the password it leaves.

The handover of an account with no verified address removes its password
(``user.services.mailbox_proof``), and allauth drops a sign-in in progress
when the password changes: the one proving the address still finishes.
"""

from __future__ import annotations

import pytest
from allauth.mfa.models import Authenticator
from django.core import mail
from rest_framework import status

from order.factories.order import OrderFactory
from tests.integration.user.test_mailbox_proof import (
    MAILBOX,
    PASSWORD,
    _assert_earlier_ways_in_ended,
    _call,
    _code_in,
    _code_mail_to,
    _owner_of,
    _password_sign_in,
    _signed_in,
    _unproven_account,
    _verify_pending_email,
)
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db


def test_a_password_sign_in_goes_on_past_the_handover():
    """The handover removes the password the sign-in started with, and the
    code it was sent still signs in: it proved the mailbox."""
    account, earlier_tokens = _unproven_account()
    Authenticator.objects.filter(user=account).delete()
    order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
    mail.outbox.clear()

    verified = _verify_pending_email(_password_sign_in(MAILBOX), MAILBOX)

    assert verified.status_code == status.HTTP_200_OK
    account.refresh_from_db()
    assert not account.has_usable_password()
    _assert_earlier_ways_in_ended(account, earlier_tokens, links=[])
    assert _signed_in(verified.json()["meta"]["session_token"])
    assert _owner_of(order) == account.pk


def test_a_first_sign_in_by_code_removes_its_signups_password():
    """allauth's rule, in the signup's own session too: a code asked for
    proves the address alone, not who chose the password."""
    mail.outbox.clear()
    created = _call(
        "post", "/auth/signup", {"email": MAILBOX, "password": PASSWORD}
    )
    token = created.json()["meta"]["session_token"]
    mail.outbox.clear()
    requested = _call(
        "post", "/auth/code/request", {"email": MAILBOX}, token=token
    )

    confirmed = _call(
        "post",
        "/auth/code/confirm",
        {"code": _code_in(_code_mail_to(MAILBOX))},
        token=requested.json()["meta"].get("session_token", token),
    )

    assert confirmed.status_code == status.HTTP_200_OK
    account = UserAccount.objects.get(email=MAILBOX)
    assert not account.has_usable_password()
