"""What a person refused goes along when their address is corrected or
changed (``user.services.subscription.carry_opt_outs``): at the sign-up, in
the account and on an order. Rows are added to the new address, none is
lifted, and the old address keeps its own.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from emails import optout
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    EmailOptOut,
)
from tests.utils.admin_forms import submit_change_page
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services.subscription import carry_opt_outs, set_marketing_preferences

pytestmark = pytest.mark.django_db

TYPED = "marai@example.com"
RIGHT = "maria@example.com"
PASSWORD = "S3cure-pass-phrase!"
REVIEW = "order.review_request"
REMINDER = "cart.checkout_abandoned"
RESTOCK = "product.restock_alert"
Source = EmailOptOut.Source


def _call(method: str, path: str, body=None, token=None):
    headers = {"HTTP_X_SESSION_TOKEN": token} if token else {}
    return getattr(Client(), method)(
        f"/_allauth/app/v1{path}",
        data=json.dumps(body) if body is not None else None,
        content_type="application/json",
        **headers,
    )


def _code_to(address: str) -> str:
    [message] = [m for m in mail.outbox if m.to == [address]]
    [code] = [p for p in message.body.split() if p.isdigit() and len(p) == 6]
    mail.outbox.clear()
    return code


def _refuse(address: str, type_key: str, source, *except_types: str):
    return EmailOptOut.objects.create(
        address_hash=optout.address_hash(address),
        type_key=type_key,
        source=source,
        except_types=list(except_types),
    )


def rows(address: str) -> list[tuple[str, str, list[str]]]:
    return list(
        EmailOptOut.objects.filter(address_hash=optout.address_hash(address))
        .order_by("type_key")
        .values_list("type_key", "source", "except_types")
    )


REFUSED = [(MARKETING_WITHOUT_CONSENT, Source.SIGNUP, [])]


class TestTheSignUpAddressIsCorrected:
    def _sign_up(self, **extra) -> str:
        signed_up = _call(
            "post",
            "/auth/signup",
            {"email": TYPED, "password": PASSWORD, **extra},
        )
        assert signed_up.status_code == 401, signed_up.json()
        mail.outbox.clear()
        return signed_up.json()["meta"]["session_token"]

    def test_the_refusal_holds_for_the_corrected_address(self):
        session = self._sign_up(marketing_opt_out=True)

        corrected = _call(
            "post", "/account/email", {"email": RIGHT}, token=session
        )

        assert corrected.status_code == 200, corrected.json()
        assert rows(RIGHT) == REFUSED
        verified = _call(
            "post",
            "/auth/email/verify",
            {"key": _code_to(RIGHT)},
            token=session,
        )
        assert verified.status_code == 200, verified.json()
        assert UserAccount.objects.get().email == RIGHT
        assert rows(RIGHT) == REFUSED
        assert rows(TYPED) == REFUSED

    def test_a_sign_up_that_refused_nothing_leaves_nothing(self):
        session = self._sign_up()

        corrected = _call(
            "post", "/account/email", {"email": RIGHT}, token=session
        )

        assert corrected.status_code == 200, corrected.json()
        assert UserAccount.objects.get().email == RIGHT
        assert not EmailOptOut.objects.exists()

    def test_an_address_that_has_an_account_is_left_alone(self):
        """allauth then changes nothing and answers the same."""
        owner = UserAccountFactory(email=RIGHT, num_addresses=0)
        EmailAddress.objects.create(
            user=owner, email=RIGHT, verified=True, primary=True
        )
        session = self._sign_up(marketing_opt_out=True)

        corrected = _call(
            "post", "/account/email", {"email": RIGHT}, token=session
        )

        assert corrected.status_code == 200, corrected.json()
        assert rows(RIGHT) == []
        assert rows(TYPED) == REFUSED


class TestTheAccountsAddressChanges:
    def test_from_the_moment_the_new_one_is_proven(self):
        account = UserAccountFactory(
            email=TYPED, plain_password=PASSWORD, num_addresses=0
        )
        EmailAddress.objects.create(
            user=account, email=TYPED, verified=True, primary=True
        )
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK, RESTOCK)
        cache.clear()
        session = _call(
            "post", "/auth/login", {"email": TYPED, "password": PASSWORD}
        ).json()["meta"]["session_token"]
        mail.outbox.clear()

        added = _call("post", "/account/email", {"email": RIGHT}, token=session)
        assert added.status_code == 200, added.json()
        assert rows(RIGHT) == []
        verified = _call(
            "post",
            "/auth/email/verify",
            {"key": _code_to(RIGHT)},
            token=session,
        )

        assert verified.status_code == 200, verified.json()
        account.refresh_from_db()
        assert account.email == RIGHT
        kept = [(EVERY_MARKETING_TYPE, Source.LINK, [RESTOCK])]
        assert rows(RIGHT) == kept
        assert rows(TYPED) == kept

    def test_by_a_superuser_in_the_admin(self, staff_client):
        customer = UserAccount.objects.create_user(
            email=TYPED, username="maria", password=PASSWORD
        )
        _refuse(TYPED, REVIEW, Source.ACCOUNT)

        response = submit_change_page(
            staff_client,
            reverse("admin:user_useraccount_change", args=[customer.pk]),
            email=RIGHT,
            image="",  # as a browser posts a file field nobody touched
        )

        assert response.status_code == 302, response.status_code
        customer.refresh_from_db()
        assert customer.email == RIGHT
        assert rows(RIGHT) == [(REVIEW, Source.ACCOUNT, [])]

    def test_by_way_of_no_address(self):
        """allauth removes the old address before it writes the new one."""
        account = UserAccountFactory(email=TYPED, num_addresses=0)
        _refuse(TYPED, REVIEW, Source.ACCOUNT)

        for address in ("", RIGHT):
            account.email = address
            account.save(update_fields=["email"])

        assert rows(RIGHT) == [(REVIEW, Source.ACCOUNT, [])]

    def test_what_was_lifted_since_stays_lifted(self):
        """A copy of the account read before the change, refreshed after it
        and saved, carries nothing a second time."""
        account = UserAccountFactory(email=TYPED, num_addresses=0)
        _refuse(TYPED, REVIEW, Source.ACCOUNT)
        earlier = UserAccount.objects.get(pk=account.pk)
        account.email = RIGHT
        account.save()
        set_marketing_preferences(
            RIGHT, account_pk=account.pk, choices={REVIEW: True}
        )

        earlier.refresh_from_db()
        earlier.save()

        assert rows(RIGHT) == []


class TestAnOrdersAddressIsCorrected:
    @pytest.fixture
    def order(self):
        _refuse(TYPED, MARKETING_WITHOUT_CONSENT, Source.CHECKOUT)
        return order_with_voucher("acs", None, email=TYPED)

    def test_by_staff(self, order, staff_client):
        response = submit_change_page(
            staff_client,
            reverse("admin:order_order_change", args=[order.pk]),
            email=RIGHT,
        )

        assert response.status_code == 302, response.status_code
        order.refresh_from_db()
        assert order.email == RIGHT
        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, Source.CHECKOUT, [])]

    def _patch(self, order, **body):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(order.user)
        return client.patch(
            reverse("order-detail", args=[order.pk]), body, format="json"
        )

    def test_by_the_buyer(self, order):
        response = self._patch(order, email=RIGHT)

        assert response.status_code == 200, response.data
        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, Source.CHECKOUT, [])]

    def test_an_edit_that_leaves_the_address_moves_nothing(self, order):
        with patch("user.models.address_owner.carry_opt_outs") as carry:
            response = self._patch(order, customer_notes="Ring twice")

        assert response.status_code == 200, response.data
        carry.assert_not_called()

    def test_the_address_and_the_refusals_change_together(self, order):
        with patch(
            "user.models.address_owner.carry_opt_outs",
            side_effect=RuntimeError("the database went away"),
        ):
            order.email = RIGHT
            with pytest.raises(RuntimeError):
                order.save()

        order.refresh_from_db()
        assert order.email == TYPED


class TestWhatTheNewAddressAlreadyRefused:
    def test_stands_and_a_type_either_refuses_stays_refused(self):
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK, RESTOCK, REVIEW)
        _refuse(TYPED, REMINDER, Source.ACCOUNT)
        _refuse(RIGHT, EVERY_MARKETING_TYPE, Source.STAFF, REVIEW, REMINDER)
        _refuse(RIGHT, RESTOCK, Source.ONE_CLICK)

        carry_opt_outs(TYPED, RIGHT)

        assert rows(RIGHT) == [
            (EVERY_MARKETING_TYPE, Source.STAFF, [REVIEW]),
            (REMINDER, Source.ACCOUNT, []),
            (RESTOCK, Source.ONE_CLICK, []),
        ]

    def test_a_row_without_exceptions_gains_none(self):
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK, RESTOCK)
        _refuse(RIGHT, EVERY_MARKETING_TYPE, Source.STAFF)

        carry_opt_outs(TYPED, RIGHT)

        assert rows(RIGHT) == [(EVERY_MARKETING_TYPE, Source.STAFF, [])]

    def test_a_carried_refusal_keeps_its_date(self):
        """Staff read when the customer refused, beside where."""
        refused = _refuse(TYPED, REVIEW, Source.LINK)
        then = timezone.now() - timedelta(days=90)
        EmailOptOut.objects.filter(pk=refused.pk).update(created_at=then)

        carry_opt_outs(TYPED, RIGHT)

        carried = EmailOptOut.objects.get(
            address_hash=optout.address_hash(RIGHT)
        )
        assert carried.created_at == then

    def test_the_same_mailbox_in_other_letters_is_no_change(self):
        _refuse(TYPED, REVIEW, Source.LINK)

        carry_opt_outs(TYPED, TYPED.upper())

        assert EmailOptOut.objects.count() == 1


@pytest.fixture
def staff_client():
    user = get_user_model().objects.create_superuser(
        username="boss", email="boss@example.com", password="x"
    )
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client
