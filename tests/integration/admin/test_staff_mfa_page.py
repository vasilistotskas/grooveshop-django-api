"""The account menu's "Two-step verification": a signed-in staff member
connects another authenticator app, or makes new recovery codes.

The old app and codes stop at the moment the new ones exist, never before; a
proof is good for this session, this account and what it was given against;
and whatever else was signed in with the old app ends. ``tests_mt/
test_staff_mfa_page_on_a_store_host.py`` has the two schemas; the sign-in's own
steps are in ``test_staff_mfa.py``.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext
from kombu.exceptions import OperationalError

from admin import staff_mfa
from admin.staff_mfa import Step
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.models import DeferredDispatch, PlatformStaffToken
from tenant.staff_login_limits import StaffLoginUnavailable
from tests.utils.concurrency import in_thread
from tests.utils.redis import stopped_cache
from tests.utils.totp import frozen_totp_clock, totp_code, totp_step_moved
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

PASSWORD = "S3cure-passw0rd!"
EXPIRED = "Nothing was changed here: start again."
WRONG = "That code is not correct."


@pytest.fixture(autouse=True)
def _held_totp_step():
    with frozen_totp_clock():
        yield


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    """The session engine production runs, and a platform admin to link to:
    this lane replaces the first and has no second host."""
    settings.SESSION_ENGINE = "core.session_store"
    settings.PUBLIC_SCHEMA_URLCONF = settings.ROOT_URLCONF


@pytest.fixture(autouse=True)
def _fresh_state():
    cache.clear()
    mail.outbox.clear()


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


@pytest.fixture
def person() -> Person:
    return Person()


def _url() -> str:
    return reverse("admin:two_step_verification")


def _post(client, step, **data):
    """Post one step; the page the redirect leads to, or the refused one."""
    return client.post(_url(), {"step_posted": step, **data}, follow=True)


def _prove(client, code, action="connect"):
    return _post(client, "code", action=action, otp_code=code)


def _form(response):
    return response.context["form"]


def _new_app(client, code):
    """Prove with *code* and return the secret of the app to connect."""
    form = _form(_prove(client, code))
    assert form.step is Step.ENROL, form.errors
    return form.enrolment.secret


def _connect(client, code) -> tuple[str, tuple[str, ...]]:
    secret = _new_app(client, code)
    form = _form(_post(client, "enrol", otp_code=totp_code(secret)))
    assert form.step is Step.RECOVERY, form.errors
    return secret, form.recovery_codes


def _codes_on(response) -> list[str]:
    """The recovery codes on the page itself. Not from the context: the test
    client collects every template rendered in the process, another thread's
    too."""
    return re.findall(r"<li [^>]*>(\d{8})</li>", response.content.decode())


def _signed_in(client) -> bool:
    return client.get(_url()).status_code == 200


def _signs_in(person, code) -> bool:
    """Whether *code* completes a sign-in in a browser of its own."""
    client = Client()
    login = reverse("admin:login")
    client.post(
        login,
        {
            "step": "password",
            "username": person.user.email,
            "password": PASSWORD,
        },
    )
    client.post(login, {"step": "code", "otp_code": code})
    return SESSION_KEY in client.session


class TestThePage:
    def test_it_shows_the_app_and_the_codes_left(self, person):
        connected_at = timezone.now() - timedelta(days=400)
        Authenticator.objects.filter(type="totp").update(
            created_at=connected_at
        )

        response = person.browser().get(_url())

        overview = response.context["overview"]
        assert response.status_code == 200
        assert (overview.connected_at, overview.codes_left) == (
            connected_at,
            10,
        )
        assert overview.few_codes is False
        assert "You have few recovery codes left" not in (
            response.content.decode()
        )

    @pytest.mark.parametrize(("used", "warned"), [(6, False), (7, True)])
    def test_three_codes_or_fewer_are_few(self, person, used, warned):
        for code in person.codes[:used]:
            person.rows()["recovery_codes"].wrap().validate_code(code)

        response = person.browser().get(_url())

        assert response.context["overview"].codes_left == 10 - used
        assert (
            "You have few recovery codes left" in response.content.decode()
        ) is warned

    def test_the_two_code_fields_have_their_own_ids(self, person):
        body = person.browser().get(_url()).content.decode()

        assert body.count('id="id_connect_otp_code"') == 1
        assert body.count('id="id_codes_otp_code"') == 1
        assert body.count("csrfmiddlewaretoken") >= 2

    def test_an_account_with_no_app_is_told_where_it_gets_one(self, person):
        client = person.browser()
        Authenticator.objects.all().delete()

        response = client.get(_url())

        assert response.context["overview"] is None
        assert "no authenticator app yet" in response.content.decode()

    def test_it_needs_a_staff_sign_in(self, person):
        response = Client().get(_url())

        assert response.status_code == 302
        assert reverse("admin:login") in response["Location"]

    def test_a_session_of_another_backend_is_refused(self, person):
        client = Client()
        client.force_login(
            person.user, backend="django.contrib.auth.backends.ModelBackend"
        )

        response = client.post(
            _url(),
            {
                "step_posted": "code",
                "action": "connect",
                "otp_code": person.codes[0],
            },
        )

        assert response.status_code == 302
        assert reverse("admin:login") in response["Location"]
        assert len(person.unused_codes()) == 10

    def test_it_is_never_cached(self, person):
        assert "no-store" in person.browser().get(_url())["Cache-Control"]


class TestTheAccountMenu:
    def _links(self, user):
        client = Client()
        client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
        return [
            (link["title"], link["link"])
            for link in client.get(_url()).context["account_links"]
        ]

    def test_it_stands_beside_change_password(self, person):
        assert self._links(person.user) == [
            ("Change password", reverse("admin:password_change")),
            ("Two-step verification", _url()),
        ]

    def test_an_account_with_no_password_has_none_to_change(self, person):
        person.user.set_unusable_password()
        person.user.save()

        assert self._links(person.user) == [("Two-step verification", _url())]

    def test_the_sign_in_page_has_no_links(self):
        response = Client().get(reverse("admin:login"), follow=True)

        assert response.context["account_links"] == []


class TestConnectAnotherApp:
    @pytest.mark.parametrize("proof", ["app", "recovery"])
    def test_a_code_opens_the_set_up_and_changes_nothing(self, person, proof):
        client = person.browser()
        before = person.rows()["totp"].pk
        code = totp_code(person.secret) if proof == "app" else person.codes[0]

        response = _prove(client, code)

        form = _form(response)
        body = response.content.decode()
        assert form.step is Step.ENROL
        assert form.enrolment.secret in body
        assert form.enrolment.secret != person.secret
        assert "<svg" in body
        assert person.rows()["totp"].pk == before
        assert person.app_secret() == person.secret
        assert len(person.unused_codes()) == (10 if proof == "app" else 9)

    def test_the_new_app_replaces_the_old_one_and_its_codes(self, person):
        client = person.browser()

        secret, codes = _connect(client, person.codes[0])

        assert person.app_secret() == secret
        assert list(codes) == person.unused_codes()
        assert len(codes) == 10
        assert not set(codes) & set(person.codes)
        with totp_step_moved(1):
            assert not _signs_in(person, totp_code(person.secret))
            assert not _signs_in(person, person.codes[1])
            assert _signs_in(person, totp_code(secret))
            assert _signs_in(person, codes[0])

    def test_the_codes_are_shown_until_they_are_kept(self, person):
        client = person.browser()
        _secret, codes = _connect(client, person.codes[0])

        again = client.get(_url())
        done = _post(client, "recovery")
        after = client.get(_url())

        assert _form(again).recovery_codes == codes
        assert all(code in again.content.decode() for code in codes)
        assert _form(done).step is Step.CODE
        assert "Keep the recovery codes somewhere safe" in (
            done.content.decode()
        )
        assert not any(code in after.content.decode() for code in codes)
        assert staff_mfa.CHANGE_SESSION_KEY not in client.session
        assert staff_mfa.ENROLMENT_SESSION_KEY not in client.session

    @pytest.mark.parametrize("code", ["000000", "", "   "])
    def test_no_code_no_set_up(self, person, code):
        client = person.browser()

        response = _prove(client, code)

        assert _form(response).step is Step.CODE
        assert _form(response).errors
        assert staff_mfa.CHANGE_SESSION_KEY not in client.session

    def test_a_wrong_first_code_keeps_the_old_app(self, person):
        client = person.browser()
        secret = _new_app(client, person.codes[0])

        response = _post(client, "enrol", otp_code="000000")

        assert WRONG in str(_form(response).errors)
        assert _form(response).enrolment.secret == secret
        assert person.app_secret() == person.secret
        with totp_step_moved(1):
            assert _signs_in(person, totp_code(person.secret))

    @pytest.mark.parametrize("how", ["cancel", "leave"])
    def test_leaving_half_way_changes_nothing(self, person, how, settings):
        client = person.browser()
        secret = _new_app(client, person.codes[0])
        if how == "cancel":
            response = _post(client, "enrol", cancel="1")
        else:
            settings.STAFF_MFA_PENDING_SIGN_IN_SECONDS = 0
            response = client.get(_url())

        assert _form(response).step is Step.CODE
        assert not _form(response).errors
        assert staff_mfa.ENROLMENT_SESSION_KEY not in client.session
        late = _post(client, "enrol", otp_code=totp_code(secret))
        assert EXPIRED in str(_form(late).errors)
        assert person.app_secret() == person.secret
        assert person.unused_codes() == person.codes[1:]

    def test_a_get_with_the_code_in_the_address_changes_nothing(self, person):
        client = person.browser()
        secret = _new_app(client, person.codes[0])

        response = client.get(
            _url(), {"step_posted": "enrol", "otp_code": totp_code(secret)}
        )

        assert _form(response).step is Step.ENROL
        assert person.app_secret() == person.secret

    def test_an_unknown_action_spends_no_code(self, person):
        response = _prove(person.browser(), person.codes[0], action="other")

        assert _form(response).errors
        assert person.unused_codes() == person.codes

    def test_a_set_up_that_fails_half_way_keeps_the_old_app(
        self, person, monkeypatch
    ):
        client = person.browser()
        secret = _new_app(client, person.codes[0])

        def unavailable(user):
            raise StaffLoginUnavailable

        with monkeypatch.context() as patched:
            patched.setattr(staff_mfa, "clear_failures", unavailable)
            response = _post(client, "enrol", otp_code=totp_code(secret))

        assert "temporarily unavailable" in str(_form(response).errors)
        assert person.app_secret() == person.secret
        assert person.unused_codes() == person.codes[1:]
        assert _signed_in(client)
        assert not mail.outbox

    def test_a_code_whose_use_cannot_be_recorded_proves_nothing(
        self, person, monkeypatch
    ):
        client = person.browser()
        monkeypatch.setattr(totp_auth, "cache", stopped_cache())

        response = _prove(client, totp_code(person.secret))

        assert "temporarily unavailable" in str(_form(response).errors)
        assert staff_mfa.CHANGE_SESSION_KEY not in client.session


class TestNewRecoveryCodes:
    def _confirm(self, client, code):
        form = _form(_prove(client, code, action="codes"))
        assert form.step is Step.NEW_CODES, form.errors

    def test_a_code_of_the_app_makes_ten_and_ends_the_old(self, person):
        client = person.browser()
        self._confirm(client, totp_code(person.secret))
        assert person.unused_codes() == person.codes

        form = _form(_post(client, "new_codes"))

        assert form.step is Step.RECOVERY
        assert list(form.recovery_codes) == person.unused_codes()
        assert len(form.recovery_codes) == 10
        assert not set(form.recovery_codes) & set(person.codes)
        assert person.app_secret() == person.secret
        assert not _signs_in(person, person.codes[0])
        assert _signs_in(person, form.recovery_codes[0])

    def test_a_recovery_code_is_refused_unspent(self, person):
        client = person.browser()

        response = _prove(client, person.codes[0], action="codes")

        assert WRONG in str(_form(response).errors)
        assert response.context["codes_form"].errors
        assert not response.context["connect_form"].errors
        assert person.unused_codes() == person.codes

    def test_the_proof_is_spent_by_the_codes(self, person):
        client = person.browser()
        self._confirm(client, totp_code(person.secret))
        codes = _form(_post(client, "new_codes")).recovery_codes

        again = _form(_post(client, "new_codes"))
        _post(client, "recovery")
        later = _form(_post(client, "new_codes"))

        assert again.recovery_codes == codes
        assert EXPIRED in str(later.errors)
        assert person.unused_codes() == list(codes)

    def test_a_proof_for_codes_connects_no_app(self, person):
        client = person.browser()
        self._confirm(client, totp_code(person.secret))

        response = _post(client, "enrol", otp_code="000000")

        assert _form(response).step is Step.NEW_CODES
        assert person.app_secret() == person.secret

    def test_the_other_sessions_go_on(self, person):
        client, other = person.browser(), person.browser()
        self._confirm(client, totp_code(person.secret))

        _post(client, "new_codes")

        assert _signed_in(client)
        assert _signed_in(other)


class TestTheProof:
    def test_five_wrong_codes_lock_the_page_and_the_sign_in(self, person):
        client = person.browser()
        for _ in range(staff_mfa.MAX_FAILURES):
            _prove(client, "000000")

        with totp_step_moved(1):
            response = _prove(client, totp_code(person.secret))

            assert "Too many wrong codes" in str(_form(response).errors)
            assert not _signs_in(person, totp_code(person.secret))

    def test_a_copy_of_the_cookie_does_not_see_the_secret(self, person):
        client, thief = person.browser(), Client()
        thief.cookies[settings.SESSION_COOKIE_NAME] = client.session.session_key
        assert _signed_in(thief)

        secret = _new_app(client, person.codes[0])

        response = thief.get(_url())
        assert response.status_code == 302
        assert secret not in response.content.decode()

    def test_it_is_worth_nothing_in_another_session(self, person):
        client, other = person.browser(), person.browser()
        secret = _new_app(client, person.codes[0])

        response = _post(other, "enrol", otp_code=totp_code(secret))

        assert EXPIRED in str(_form(response).errors)
        assert person.app_secret() == person.secret

    def test_it_is_worth_nothing_for_another_account(self, person):
        client = person.browser()
        secret = _new_app(client, person.codes[0])
        other = Person()
        session = client.session
        session[staff_mfa.CHANGE_SESSION_KEY]["user_id"] = other.user.pk
        session.save()

        response = _post(client, "enrol", otp_code=totp_code(secret))

        assert EXPIRED in str(_form(response).errors)
        assert other.app_secret() == other.secret
        assert person.app_secret() == person.secret

    def test_a_password_changed_meanwhile_ends_it(self, person):
        client = person.browser()
        secret = _new_app(client, person.codes[0])
        person.user.refresh_from_db()
        person.user.set_password("An0ther-passw0rd!")
        person.user.save()
        # As if the session itself had been carried over the change.
        session = client.session
        session[HASH_SESSION_KEY] = person.user.get_session_auth_hash()
        session.save()

        response = _post(client, "enrol", otp_code=totp_code(secret))

        assert EXPIRED in str(_form(response).errors)
        assert person.app_secret() == person.secret

    def test_codes_made_in_another_browser_end_it(self, person):
        client, other = person.browser(), person.browser()
        for browser, moved in ((client, 0), (other, 1)):
            with totp_step_moved(moved):
                proved = _prove(browser, totp_code(person.secret), "codes")
            assert _form(proved).step is Step.NEW_CODES
        first = _form(_post(client, "new_codes")).recovery_codes

        response = _post(other, "new_codes")

        assert EXPIRED in str(_form(response).errors)
        assert person.unused_codes() == list(first)

    def test_codes_that_were_replaced_are_shown_no_more(self, person):
        client = person.browser()
        _secret, codes = _connect(client, person.codes[0])
        person.rows()["recovery_codes"].delete()
        RecoveryCodes.activate(person.user)

        response = client.get(_url())

        assert _form(response).step is Step.CODE
        assert codes[0] not in response.content.decode()


class TestWhatEndsWithTheOldApp:
    def test_the_other_sessions_and_the_staff_tokens(self, person):
        client, other = person.browser(), person.browser()
        PlatformStaffToken.objects.create(person.user)
        bystander = Person()
        bystander_browser = bystander.browser()
        PlatformStaffToken.objects.create(bystander.user)

        _connect(client, person.codes[0])

        assert _signed_in(client)
        assert not _signed_in(other)
        assert _signed_in(bystander_browser)
        assert list(
            PlatformStaffToken.objects.values_list("user_id", flat=True)
        ) == [bystander.user.pk]

    def test_a_sign_in_under_way_with_the_old_app(self, person):
        half_way = Client()
        login = reverse("admin:login")
        half_way.post(
            login,
            {
                "step": "password",
                "username": person.user.email,
                "password": PASSWORD,
            },
        )
        secret, _codes = _connect(person.browser(), person.codes[0])

        with totp_step_moved(1):
            response = half_way.post(
                login, {"step": "code", "otp_code": totp_code(secret)}
            )

        assert "Your sign-in has expired." in str(
            response.context["form"].errors
        )
        assert SESSION_KEY not in half_way.session

    def test_an_account_saved_from_an_older_copy_revives_nothing(self, person):
        client, other = person.browser(), person.browser()
        stale = get_user_model().objects.get(pk=person.user.pk)
        _connect(client, person.codes[0])

        stale.first_name = "Renamed"
        stale.save()

        assert _signed_in(client)
        assert not _signed_in(other)

    def test_a_removal_by_the_platform_team_ends_them_and_a_change(
        self, person
    ):
        client = person.browser()
        secret = _new_app(client, person.codes[0])
        PlatformStaffToken.objects.create(person.user)

        call_command("reset_staff_mfa", person.user.email, stdout=StringIO())
        _post(client, "enrol", otp_code=totp_code(secret))

        assert not _signed_in(client)
        assert not PlatformStaffToken.objects.exists()
        assert person.rows() == {}

    def test_an_empty_stamp_is_djangos_own_hash(self, person):
        """So a session opened before the stamp existed goes on, and a pod
        of the release before reads one opened after it."""
        account = get_user_model()()
        account.password = "a-hash"
        plain = super(get_user_model(), account)._get_session_auth_hash()

        assert account.get_session_auth_hash() == plain
        account.security_stamp = "x"
        assert account.get_session_auth_hash() != plain


class TestTheEmail:
    def _said(self, text: str) -> str:
        """*text* in the project's language: no store is bound here."""
        with translation.override(settings.LANGUAGE_CODE):
            return gettext(text)

    def _subject_and_body(self):
        (message,) = mail.outbox
        return message.to, message.subject, message.body

    def test_another_app(self, person):
        client = person.browser()

        secret, codes = _connect(client, person.codes[0])

        to, subject, body = self._subject_and_body()
        assert to == [person.user.email]
        assert subject == self._said(
            "Two-step verification changed for {store_name}"
        ).format(store_name=settings.SITE_NAME)
        assert body.startswith(
            self._said(
                "Another authenticator app was connected to your account"
            )
        )
        assert re.search(
            r"^http://testserver/(en/)?admin/password_reset/$",
            body,
            re.MULTILINE,
        )
        whole = str(mail.outbox[0].message())
        for hidden in (secret, person.secret, *codes, "127.0.0.1"):
            assert hidden not in whole

    def test_new_codes(self, person):
        client = person.browser()
        _prove(client, totp_code(person.secret), action="codes")
        assert not mail.outbox

        _post(client, "new_codes")

        _to, _subject, body = self._subject_and_body()
        assert body.startswith(
            self._said("New recovery codes were made for your account")
        )

    def test_the_first_app_at_the_sign_in(self, person):
        Authenticator.objects.all().delete()
        client = Client()
        login = reverse("admin:login")
        secret = (
            client.post(
                login,
                {
                    "step": "password",
                    "username": person.user.email,
                    "password": PASSWORD,
                },
            )
            .context["form"]
            .enrolment.secret
        )
        assert not mail.outbox

        client.post(login, {"step": "enrol", "otp_code": totp_code(secret)})

        to, _subject, body = self._subject_and_body()
        assert to == [person.user.email]
        assert body.startswith(
            self._said("An authenticator app was connected to your account")
        )

    def test_a_removal_by_the_platform_team(self, person):
        call_command("reset_staff_mfa", person.user.email, stdout=StringIO())

        to, _subject, body = self._subject_and_body()
        assert to == [person.user.email]
        assert body.startswith(
            self._said("The authenticator app of your account was removed")
        )

    def test_nothing_removed_nothing_said(self, person):
        Authenticator.objects.all().delete()

        call_command("reset_staff_mfa", person.user.email, stdout=StringIO())

        assert not mail.outbox

    def test_a_queue_that_is_down_does_not_undo_the_change(self, person):
        client = person.browser()
        with patch(
            "tenant.tasks.send_staff_mfa_changed_email.apply_async",
            side_effect=OperationalError("broker unreachable"),
        ):
            secret, _codes = _connect(client, person.codes[0])

        assert person.app_secret() == secret
        assert not mail.outbox
        assert DeferredDispatch.objects.get().task_name == (
            "tenant.tasks.send_staff_mfa_changed_email"
        )


def test_no_secret_and_no_code_reaches_a_log(person, caplog):
    caplog.set_level(logging.DEBUG)
    client = person.browser()
    _prove(client, "123456")

    secret, codes = _connect(client, person.codes[0])

    logged = "\n".join(
        f"{record.getMessage()} {vars(record)}" for record in caplog.records
    )
    assert "Staff second factor changed" in logged
    for hidden in (secret, person.secret, "123456", *codes, *person.codes):
        assert hidden not in logged
    changed = [r for r in caplog.records if r.name == "admin.staff_mfa"][-1]
    assert (changed.user_id, changed.change) == (person.user.pk, "replaced")


@pytest.mark.django_db(transaction=True)
class TestTwoAtOnce:
    """Both requests have read the session before either changes anything:
    they wait for the account's row, which the test holds."""

    def _together(self, person, *submits):
        failures: list[BaseException] = []
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=person.user.pk)
            workers = [in_thread(submit, failures) for submit in submits]
            waited = [worker.blocked_within(20) for worker in workers]
        for worker in workers:
            worker.finish(60)
        assert failures == []
        assert waited == [True] * len(workers)

    def _twin(self, client) -> Client:
        twin = Client()
        twin.cookies[settings.SESSION_COOKIE_NAME] = client.session.session_key
        return twin

    def test_a_double_submit_of_the_new_app_shows_the_same_codes(self, person):
        client = person.browser()
        secret = _new_app(client, person.codes[0])
        twin = self._twin(client)
        shown = []

        def submit(browser):
            shown.append(
                _codes_on(_post(browser, "enrol", otp_code=totp_code(secret)))
            )

        self._together(person, lambda: submit(client), lambda: submit(twin))

        assert person.app_secret() == secret
        assert len(person.rows()) == 2
        assert shown == [person.unused_codes()] * 2
        assert len(mail.outbox) == 1

    def test_a_double_submit_of_new_codes_shows_the_same_codes(self, person):
        client = person.browser()
        _prove(client, totp_code(person.secret), action="codes")
        twin = self._twin(client)
        shown = []

        def submit(browser):
            shown.append(_codes_on(_post(browser, "new_codes")))

        self._together(person, lambda: submit(client), lambda: submit(twin))

        assert shown == [person.unused_codes()] * 2
        assert len(mail.outbox) == 1

    def test_of_two_browsers_one_connects_its_app(self, person):
        browsers = [person.browser(), person.browser()]
        secrets = [
            _new_app(browser, code)
            for browser, code in zip(browsers, person.codes, strict=False)
        ]
        shown = {}

        def submit(index):
            shown[secrets[index]] = _codes_on(
                _post(
                    browsers[index], "enrol", otp_code=totp_code(secrets[index])
                )
            )

        self._together(person, lambda: submit(0), lambda: submit(1))

        assert {app: codes for app, codes in shown.items() if codes} == {
            person.app_secret(): person.unused_codes()
        }
        assert [_signed_in(browser) for browser in browsers].count(True) == 1

    def test_a_double_submit_of_the_proof_signs_nobody_out(self, person):
        """The first gives the session a new key; the second, under the old
        one, must not have the browser drop its cookie."""
        client = person.browser()
        twin = self._twin(client)
        answers = []

        def submit(browser, code):
            answers.append(
                browser.post(
                    _url(),
                    {
                        "step_posted": "code",
                        "action": "connect",
                        "otp_code": code,
                    },
                )
            )

        self._together(
            person,
            lambda: submit(client, person.codes[0]),
            lambda: submit(twin, person.codes[1]),
        )

        cookies = [
            answer.cookies[settings.SESSION_COOKIE_NAME].value
            for answer in answers
            if settings.SESSION_COOKIE_NAME in answer.cookies
        ]
        assert [answer.status_code for answer in answers] == [302, 302]
        assert len(cookies) == 1
        assert cookies[0]
        assert len(person.unused_codes()) == 9
