"""The daily limits on a code that proves an address, on a sign-up's mails and on
the code that confirms it is you (``user.code_attempts``)."""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import translation
from rest_framework import status

from tests.integration.user.test_code_attempts import (
    BASE,
    CUSTOMER,
    LIMIT,
    PASSWORD,
    _call,
    _code,
    _end_waits,
    _limit,  # noqa: F401
)
from tests.utils.kept_signups import kept
from user.code_attempts import CodeAttempts, SignUpMails
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

NEW = "new@example.com"
HELD = "held@example.com"
UNPROVEN = "unproven@example.com"
USED_UP = [
    {
        "code": "code_attempts_used_up",
        "message": "Too many wrong codes were entered for this address "
        "today. Try again tomorrow.",
    }
]


def _account(email, verified=True) -> UserAccount:
    account = UserAccountFactory(
        email=email, num_addresses=0, plain_password=PASSWORD
    )
    EmailAddress.objects.create(
        user=account, email=email, verified=verified, primary=True
    )
    return account


def _use_up(email, purpose="prove_address", times=LIMIT) -> None:
    for _ in range(times):
        assert CodeAttempts(purpose, email).take()


def _sign_up(email):
    mail.outbox.clear()
    return _call("/auth/signup", {"email": email, "password": PASSWORD})


def _log_in(email):
    mail.outbox.clear()
    return _call("/auth/login", {"email": email, "password": PASSWORD})


def _token(response) -> str:
    return response.json()["meta"]["session_token"]


def _enter(token, code="wrong!"):
    return _call("/auth/email/verify", {"key": code}, token)


def _refused(response) -> bool:
    return (
        response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        and response.json()["errors"] == USED_UP
    )


#: Every way a code proves an address: how it begins, and the address.
def _a_sign_up() -> tuple[str, str]:
    return _token(_sign_up(NEW)), NEW


def _an_unproven_account() -> tuple[str, str]:
    _account(UNPROVEN, verified=False)
    return _token(_log_in(UNPROVEN)), UNPROVEN


def _a_customers_new_address() -> tuple[str, str]:
    _account(CUSTOMER)
    token = _token(_log_in(CUSTOMER))
    _call("/account/email", {"email": NEW}, token)
    return token, NEW


WAYS = [_a_sign_up, _an_unproven_account, _a_customers_new_address]


@pytest.mark.parametrize("way", WAYS)
class TestEveryWayToProveAnAddress:
    def test_wrong_codes_are_counted(self, way):
        token, address = way()
        _use_up(address, times=LIMIT - 2)

        answers = [_enter(token) for _ in range(3)]

        assert [a.status_code for a in answers] == [400, 400, 429]
        assert _refused(answers[-1])

    def test_a_code_asked_about_is_counted(self, way):
        """allauth answers a ``GET`` whether a code is right."""
        token, address = way()
        code = _code()

        def ask(key):
            return Client().get(
                f"{BASE}/auth/email/verify",
                headers={
                    "X-Session-Token": token,
                    "X-Email-Verification-Key": key,
                    "X-Language": "en",
                },
            )

        for _ in range(LIMIT + 1):
            assert ask(" ").status_code == status.HTTP_400_BAD_REQUEST
            assert ask(code).status_code == status.HTTP_200_OK
        _use_up(address, times=LIMIT - 1)
        assert ask("wrong!").status_code == status.HTTP_400_BAD_REQUEST
        assert _refused(ask(code))

    def test_the_right_code_is_not_counted(self, way):
        token, address = way()
        _use_up(address, times=LIMIT - 1)

        assert _enter(token, _code()).status_code == status.HTTP_200_OK
        assert not CodeAttempts("prove_address", address).used_up()

    def test_past_the_limit_no_code_is_looked_at_or_mailed(self, way):
        token, address = way()
        code = _code()
        mail.outbox.clear()
        _use_up(address)

        assert _refused(_enter(token, code))
        assert _refused(_call("/auth/email/verify/resend", token=token))
        assert mail.outbox == []
        assert not EmailAddress.objects.filter(
            email=address, verified=True
        ).exists()

    def test_on_the_page(self, way):
        browser = Client()
        address = _begin_on_the_page(browser, way)
        page = reverse("account_email_verification_sent")
        code = _code()
        with translation.override("el"):
            text = str(CodeAttempts("prove_address", address).text)
        _use_up(address)
        mail.outbox.clear()

        for body in ({"code": code}, {"action": "resend"}):
            response = browser.post(page, body)

            assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            html = response.content.decode()
            assert text in html
            assert 'name="code"' in html
        assert mail.outbox == []


def _begin_on_the_page(browser, way) -> str:
    _end_waits()
    mail.outbox.clear()
    if way is _a_sign_up:
        browser.post(
            reverse("account_signup"),
            {"email": NEW, "password1": PASSWORD, "password2": PASSWORD},
        )
        return NEW
    email = UNPROVEN if way is _an_unproven_account else CUSTOMER
    _account(email, verified=email == CUSTOMER)
    browser.post(
        reverse("account_login"), {"login": email, "password": PASSWORD}
    )
    if email == CUSTOMER:
        browser.post(reverse("account_email"), {"action_add": "", "email": NEW})
        return NEW
    return UNPROVEN


def test_the_ways_share_one_count():
    """Whichever way a code for the address is entered."""
    token, _address = _a_customers_new_address()
    for _ in range(2):
        _enter(token)
    _end_waits()
    from_another = _token(_sign_up(NEW))
    for _ in range(2):
        _enter(from_another)

    assert _refused(_enter(from_another))
    assert _refused(_enter(token))


@pytest.mark.parametrize("way", [_a_sign_up, _a_customers_new_address])
class TestAnAddressRegisteredInTheMeantime:
    def test_a_right_code_is_not_counted(self, way):
        token, address = way()
        code = _code()
        _account(address)
        _use_up(address, times=LIMIT - 1)

        for response in (
            _enter(token, code),
            Client().get(
                f"{BASE}/auth/email/verify",
                headers={
                    "X-Session-Token": token,
                    "X-Email-Verification-Key": code,
                    "X-Language": "en",
                },
            ),
        ):
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert [e["code"] for e in response.json()["errors"]] == [
                "email_taken"
            ]
        assert not CodeAttempts("prove_address", address).used_up()
        wrong = _enter(token, "wrong!")
        assert wrong.status_code == status.HTTP_400_BAD_REQUEST
        assert [e["code"] for e in wrong.json()["errors"]] == ["incorrect_code"]
        assert CodeAttempts("prove_address", address).used_up()

    def test_nor_on_the_page(self, way):
        browser = Client()
        address = _begin_on_the_page(browser, way)
        code = _code()
        _account(address)
        _use_up(address, times=LIMIT - 1)

        response = browser.post(
            reverse("account_email_verification_sent"), {"code": code}
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.context["form"].has_error("code", "email_taken")
        assert not CodeAttempts("prove_address", address).used_up()


class TestPastTheLimit:
    @pytest.fixture(autouse=True)
    def _accounts(self):
        _account(HELD)

    @pytest.mark.parametrize("email", [NEW, HELD])
    def test_a_sign_up_begins_nothing(self, email):
        _use_up(email)

        assert _refused(_sign_up(email))
        assert mail.outbox == []
        assert kept() == []

    @pytest.mark.parametrize("email", [NEW, HELD])
    def test_a_sign_up_is_not_corrected_to_it(self, email):
        token = _token(_sign_up("typed@example.com"))
        code = _code()
        _use_up(email)
        mail.outbox.clear()

        assert _refused(_call("/account/email", {"email": email}, token))
        assert mail.outbox == []
        assert _enter(token, code).status_code == status.HTTP_200_OK

    @pytest.mark.parametrize("email", [NEW, HELD])
    def test_a_sign_ups_steps(self, email):
        token = _token(_sign_up(email))
        answers = [_enter(token) for _ in range(2)]
        _use_up(email, times=LIMIT - 2)
        answers += [
            _enter(token),
            _call("/auth/email/verify/resend", token=token),
        ]

        assert [a.status_code for a in answers] == [400, 400, 429, 429]

    @pytest.mark.parametrize("email", [NEW, HELD])
    def test_a_customer_does_not_add_it(self, email):
        account = _account(CUSTOMER)
        token = _token(_log_in(CUSTOMER))
        _use_up(email)
        mail.outbox.clear()

        assert _refused(_call("/account/email", {"email": email}, token))
        assert mail.outbox == []
        assert list(
            EmailAddress.objects.filter(user=account).values_list(
                "email", flat=True
            )
        ) == [CUSTOMER]

    def test_an_unproven_account_does_not_sign_in(self):
        _account(UNPROVEN, verified=False)
        _use_up(UNPROVEN)

        assert _refused(_log_in(UNPROVEN))
        assert mail.outbox == []

    @pytest.mark.parametrize("email", [NEW, HELD])
    def test_an_unproven_account_corrects_to_no_such_address(self, email):
        _account(UNPROVEN, verified=False)
        token = _token(_log_in(UNPROVEN))
        _use_up(email)
        mail.outbox.clear()

        assert _refused(_call("/account/email", {"email": email}, token))
        assert mail.outbox == []

    @pytest.mark.parametrize("email", [NEW, HELD])
    def test_nor_has_its_code_sent_again(self, email):
        _account(UNPROVEN, verified=False)
        token = _token(_log_in(UNPROVEN))
        corrected = _call("/account/email", {"email": email}, token)
        assert corrected.status_code == status.HTTP_200_OK
        _use_up(email)
        mail.outbox.clear()

        assert _refused(_call("/auth/email/verify/resend", token=token))
        assert mail.outbox == []

    def test_a_customer_signs_in_as_ever(self):
        _account(CUSTOMER)
        _use_up(CUSTOMER)

        assert _log_in(CUSTOMER).status_code == status.HTTP_200_OK
        token = _token(_call("/auth/code/request", {"email": CUSTOMER}))
        response = _call("/auth/code/confirm", {"code": _code()}, token)
        assert response.status_code == status.HTTP_200_OK

    def test_the_sign_up_page_says_why(self):
        _use_up(NEW)

        response = Client().post(
            reverse("account_signup"),
            {"email": NEW, "password1": PASSWORD, "password2": PASSWORD},
        )

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        with translation.override("el"):
            text = str(CodeAttempts("prove_address", NEW).text)
        html = response.content.decode()
        assert text in html
        assert 'class="account-card"' in html


class TestASignUpsMails:
    MAILS = [
        {
            "code": "sign_up_mails_used_up",
            "message": "Too many emails were sent to this address today. "
            "Read the last one, or try again tomorrow.",
        }
    ]

    @pytest.mark.parametrize("email", [NEW, HELD])
    def test_a_number_of_them_a_day(self, settings, email):
        """A sign-up, one again and a resend, whether it mailed or not."""
        settings.SIGN_UP_MAILS_PER_DAY = 3
        _account(HELD)
        token = _token(_sign_up(email))
        _token(_sign_up(email))
        resent = _call("/auth/email/verify/resend", token=token)
        assert resent.status_code == status.HTTP_200_OK
        mail.outbox.clear()

        for response in (
            _call("/auth/email/verify/resend", token=token),
            _call("/auth/signup", {"email": email, "password": PASSWORD}),
        ):
            assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            assert response.json()["errors"] == self.MAILS
        assert mail.outbox == []

    def test_the_last_code_goes_on(self, settings):
        settings.SIGN_UP_MAILS_PER_DAY = 1
        token = _token(_sign_up(NEW))
        code = _code()
        assert (
            _call("/auth/email/verify/resend", token=token).status_code == 429
        )

        assert _enter(token, code).status_code == status.HTTP_200_OK

    def test_no_other_mail_is_counted(self, settings):
        settings.SIGN_UP_MAILS_PER_DAY = 1
        _account(UNPROVEN, verified=False)
        _log_in(UNPROVEN)

        assert not SignUpMails(UNPROVEN).used_up()
        assert SignUpMails(UNPROVEN).take()


class TestTheCodeThatConfirmsItIsYou:
    TEXT = (
        "Too many wrong codes were entered for this address today. Confirm "
        "that it is you another way, or try again tomorrow."
    )

    @pytest.fixture
    def token(self) -> str:
        _account(CUSTOMER)
        token = _token(_log_in(CUSTOMER))
        asked = _call(
            "/auth/reauthenticate/code/request", {"email": CUSTOMER}, token
        )
        assert asked.status_code == status.HTTP_200_OK
        return token

    def test_on_the_api(self, token):
        path = "/auth/reauthenticate/code"
        code = _code()
        _use_up(CUSTOMER, "reauthenticate", LIMIT - 1)
        assert (
            _call(f"{path}/confirm", {"code": "wrong!"}, token).status_code
            == 400
        )
        mail.outbox.clear()

        for response in (
            _call(f"{path}/confirm", {"code": code}, token),
            _call(f"{path}/resend", token=token),
            _call(f"{path}/request", {"email": CUSTOMER}, token),
        ):
            assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            assert response.json()["errors"][0]["message"] == self.TEXT
        assert mail.outbox == []
        by_password = _call(
            "/auth/reauthenticate", {"password": PASSWORD}, token
        )
        assert by_password.status_code == status.HTTP_200_OK

    def test_a_right_one_is_not_counted(self, token):
        _use_up(CUSTOMER, "reauthenticate", LIMIT - 1)

        response = _call(
            "/auth/reauthenticate/code/confirm", {"code": _code()}, token
        )

        assert response.status_code == status.HTTP_200_OK
        assert not CodeAttempts("reauthenticate", CUSTOMER).used_up()

    def test_on_the_page(self):
        account = _account(CUSTOMER)
        browser = Client()
        browser.force_login(account)
        mail.outbox.clear()
        browser.post(
            reverse("account_request_reauthentication_code"),
            {"recipient": CUSTOMER},
        )
        code = _code()
        _use_up(CUSTOMER, "reauthenticate")
        mail.outbox.clear()
        page = reverse("account_confirm_reauthentication_code")

        for body in ({"code": code}, {"action": "resend"}):
            assert browser.post(page, body).status_code == 429
        asked = browser.post(
            reverse("account_request_reauthentication_code"),
            {"recipient": CUSTOMER},
        )
        assert asked.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert mail.outbox == []


def test_allauths_own_limits_show_the_same_page():
    """The wait between two mails to one address, on the sign-up page."""
    form = {"email": NEW, "password1": PASSWORD, "password2": PASSWORD}
    Client().post(reverse("account_signup"), form)

    response = Client().post(reverse("account_signup"), form)

    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    html = response.content.decode()
    assert 'class="account-card"' in html
    assert "<h1>" in html
