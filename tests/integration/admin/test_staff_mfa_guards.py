"""What holds the second factor's changes together: each guard has the test
that fails without it. The steps themselves are in ``test_staff_mfa_page.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from allauth.mfa.models import Authenticator
from django.conf import settings
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.db import transaction
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from admin import staff_mfa
from admin.forms import PlatformAdminAuthenticationForm
from admin.staff_mfa import Step
from admin.staff_mfa_page import StaffMfaChangeForm
from core.session_store import SessionStore
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from tests.utils.concurrency import in_thread
from tests.utils.staff import store_tenant
from tests.utils.staff_mfa_page import (
    PASSWORD,
    Person,
    connect_app,
    form_of,
    new_app,
    page_url,
    post_step,
    prove,
)
from tests.utils.totp import frozen_totp_clock, totp_code
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

TOO_MANY = "Too many wrong codes"


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = "core.session_store"
    settings.PUBLIC_SCHEMA_URLCONF = settings.ROOT_URLCONF
    cache.clear()
    mail.outbox.clear()
    with frozen_totp_clock():
        yield


@pytest.fixture
def person() -> Person:
    return Person()


class TestMistypingTheNewAppsCode:
    def test_the_last_recovery_code_is_not_lost_to_it(self, person):
        """More wrong codes than a sign-in allows, then the right one."""
        for code in person.codes[:9]:
            person.rows()["recovery_codes"].wrap().validate_code(code)
        client = person.browser()
        secret = new_app(client, person.codes[9])
        assert person.unused_codes() == []

        for _ in range(staff_mfa.MAX_FAILURES):
            wrong = post_step(client, "enrol", otp_code="000000")
            assert "That code is not correct." in str(form_of(wrong).errors)
        form = form_of(post_step(client, "enrol", otp_code=totp_code(secret)))

        assert form.step is Step.RECOVERY
        assert person.app_secret() == secret

    def test_it_is_bounded_for_less_time_than_the_proof_lives(self, person):
        client = person.browser()
        secret = new_app(client, person.codes[0])
        for _ in range(staff_mfa.MAX_SETUP_TRIES):
            post_step(client, "enrol", otp_code="000000")

        refused = post_step(client, "enrol", otp_code=totp_code(secret))

        assert TOO_MANY in str(form_of(refused).errors)
        assert person.app_secret() == person.secret
        key = cache.make_and_validate_key(
            f"global:strict:staff_mfa.setup_tries:{person.user.pk}"
        )
        left = cache._cache.get_client(key).ttl(key)
        assert 0 < left <= staff_mfa.SETUP_WINDOW_SECONDS
        assert (
            staff_mfa.SETUP_WINDOW_SECONDS
            < settings.STAFF_MFA_PENDING_SIGN_IN_SECONDS
        )
        cache.delete(f"global:strict:staff_mfa.setup_tries:{person.user.pk}")
        form = form_of(post_step(client, "enrol", otp_code=totp_code(secret)))
        assert form.step is Step.RECOVERY

    def test_it_counts_nothing_against_the_sign_in(self, person):
        client = person.browser()
        new_app(client, person.codes[0])
        for _ in range(staff_mfa.MAX_FAILURES):
            post_step(client, "enrol", otp_code="000000")

        assert cache.get(staff_mfa._failures_key(person.user)) is None

    def test_the_page_says_a_recovery_code_is_used_up(self, person):
        body = person.browser().get(page_url()).content.decode()

        assert "If you enter a recovery code here, it is used up" in body


class TestWhereTheRecoveryCodesAre:
    def _stored(self, client) -> str:
        key = client.session.session_key
        row = Session.objects.get(session_key=key)
        entry = cache.get(SessionStore.cache_key_prefix + key)
        return f"{SessionStore().decode(row.session_data)} {entry}"

    def test_a_change_leaves_none_in_the_session(self, person):
        client = person.browser()

        _secret, codes = connect_app(client, person.codes[0])

        stored = self._stored(client)
        assert staff_mfa.CHANGE_SESSION_KEY in stored
        assert [code for code in codes if code in stored] == []

    def test_a_first_sign_in_leaves_none_either(self):
        user = UserAccountFactory(
            num_addresses=0, is_staff=True, is_superuser=True
        )
        user.set_password(PASSWORD)
        user.save()
        client, login = Client(), reverse("admin:login")
        secret = form_of(
            client.post(
                login,
                {
                    "step": "password",
                    "username": user.email,
                    "password": PASSWORD,
                },
            )
        ).enrolment.secret
        codes = form_of(
            client.post(login, {"step": "enrol", "otp_code": totp_code(secret)})
        ).recovery_codes

        assert len(codes) == 10
        stored = self._stored(client)
        assert staff_mfa.PENDING_SESSION_KEY in stored
        assert [code for code in codes if code in stored] == []

    @pytest.mark.parametrize("page", ["the sign-in", "the person's own"])
    def test_codes_made_while_the_page_is_drawn_are_not_shown(
        self, person, page
    ):
        """The form has judged what was proven; its codes are read later."""
        request = RequestFactory().get("/")
        request.session = SessionStore()
        if page == "the sign-in":
            pending = staff_mfa.begin_pending(request, person.user)
        else:
            pending = staff_mfa.begin_change(
                request, person.user, Step.NEW_CODES
            )
        staff_mfa.show_recovery_codes(
            request, pending, person.user, pending.authenticators
        )
        form = (
            PlatformAdminAuthenticationForm(request)
            if page == "the sign-in"
            else StaffMfaChangeForm(request, user=person.user)
        )
        assert form.step is Step.RECOVERY
        assert list(form.recovery_codes) == person.codes

        staff_mfa._renew_recovery_codes(person.user)

        assert len(person.unused_codes()) == 10
        assert form.recovery_codes == ()

    def test_codes_made_right_after_the_change_are_not_shown(self, monkeypatch):
        """The sign-in holds the account while it connects the app, not while
        it goes on to the codes."""
        user = UserAccountFactory(
            num_addresses=0, is_staff=True, is_superuser=True
        )
        user.set_password(PASSWORD)
        user.save()
        client, login = Client(), reverse("admin:login")
        secret = form_of(
            client.post(
                login,
                {
                    "step": "password",
                    "username": user.email,
                    "password": PASSWORD,
                },
            )
        ).enrolment.secret
        show = staff_mfa.show_recovery_codes

        def another_browser_first(request, pending, user, made):
            staff_mfa._renew_recovery_codes(user)
            return show(request, pending, user, made)

        monkeypatch.setattr(
            staff_mfa, "show_recovery_codes", another_browser_first
        )
        form = form_of(
            client.post(login, {"step": "enrol", "otp_code": totp_code(secret)})
        )

        assert form.step is Step.RECOVERY
        assert form.recovery_codes == ()


def test_a_state_of_another_shape_has_another_name(person):
    """Pods of two releases serve one session while a release rolls out. When
    this fails, give both keys the next number and write the new keys here."""
    request = RequestFactory().get("/")
    request.session = SessionStore()

    staff_mfa.begin_pending(request, person.user)
    staff_mfa.begin_change(request, person.user, Step.ENROL)

    assert {
        name: sorted(state)
        for name, state in request.session.items()
        if isinstance(state, dict)
    } == {
        name: ["auth_hash", "authenticators", "issued_at", "step", "user_id"]
        for name in (
            "staff_mfa.pending_sign_in.2",
            "staff_mfa.pending_change.2",
        )
    }


def test_a_change_given_up_is_over_before_the_account_is_let_go(
    person, monkeypatch
):
    """A submit may wait for the account's row: it reads the session the
    moment the row is free, before the answer's own save of it."""
    client = person.browser()
    secret = new_app(client, person.codes[0])

    with monkeypatch.context() as late:
        late.setattr(
            SessionMiddleware,
            "process_response",
            lambda self, request, response: response,
        )
        client.post(page_url(), {StaffMfaChangeForm.CANCEL_FIELD: "1"})
    post_step(client, "enrol", otp_code=totp_code(secret))

    assert person.app_secret() == person.secret


@pytest.mark.django_db(transaction=True)
def test_a_code_is_not_judged_against_an_app_being_replaced(person):
    failures: list[BaseException] = []
    outcomes: list[str] = []

    def sign_in() -> None:
        try:
            staff_mfa.verify_second_factor(
                person.user, totp_code(person.secret)
            )
        except staff_mfa.SecondFactorWrong:
            outcomes.append("wrong")
        else:
            outcomes.append("accepted")

    with transaction.atomic():
        staff_mfa.hold_account(person.user)
        Authenticator.objects.filter(user_id=person.user.pk).delete()
        waiting = in_thread(sign_in, failures)
        waited = waiting.blocked_within(20)
    waiting.finish(30)

    assert failures == []
    assert waited is True
    assert outcomes == ["wrong"]


def test_a_set_up_ends_with_the_password_it_was_begun_with():
    """The password changed after this request had read the account."""
    user = UserAccountFactory(num_addresses=0, is_staff=True)
    request = RequestFactory().get("/")
    request.session = SessionStore()
    pending = staff_mfa.begin_pending(request, user)
    secret = staff_mfa.begin_enrolment(request, user).secret
    other = type(user).objects.get(pk=user.pk)
    other.set_password("An0ther-passw0rd!")
    other.save()

    with pytest.raises(staff_mfa.ProofSpent):
        staff_mfa.complete_enrolment(request, user, totp_code(secret), pending)

    assert not Authenticator.objects.filter(user_id=user.pk).exists()


def test_an_account_that_is_gone_is_not_held(person):
    """Deleted between the caller's read and the lock."""
    assert staff_mfa.hold_account(person.user) is True
    type(person.user).objects.filter(pk=person.user.pk).delete()

    assert staff_mfa.hold_account(person.user) is False


def test_the_codes_typed_are_kept_out_of_error_reports(person):
    response = prove(person.browser(), "000000")

    assert response.wsgi_request.sensitive_post_parameters == "__ALL__"


class TestWhoseAdminARemovalSpeaksFor:
    @pytest.fixture
    def member(self):
        return UserAccountFactory(num_addresses=0, is_staff=True)

    def _joins(self, user, store, **kwargs):
        kwargs.setdefault("is_active", True)
        UserTenantMembership.objects.create(
            user=user, tenant=store, role=TenantMembershipRole.STAFF, **kwargs
        )

    def test_the_first_store_they_joined(self, member):
        first, second = store_tenant("first"), store_tenant("second")
        self._joins(member, first)
        self._joins(member, second)

        assert staff_mfa._own_store(member) == first

    def test_not_one_they_left(self, member):
        left, store = store_tenant("left"), store_tenant("store")
        self._joins(member, left, is_active=False)
        self._joins(member, store)

        assert staff_mfa._own_store(member) == store

    @pytest.mark.parametrize(
        "closed", [{"suspended_at": timezone.now()}, {"is_active": False}]
    )
    def test_not_one_that_is_closed(self, member, closed):
        shut, store = store_tenant("shut", **closed), store_tenant("store")
        self._joins(member, shut)
        self._joins(member, store)

        assert staff_mfa._own_store(member) == store

    def test_none_without_a_store(self, member):
        assert staff_mfa._own_store(member) is None


class TestEachFormIsSentOnce:
    """A step can give the session a new key; the script sends a marked form
    once (``admin/js/staff_login.js``)."""

    FORM = re.compile(r"<form[^>]*method=\"post\"[^>]*>")

    @pytest.mark.parametrize(
        "template", ["login.html", "two_step_verification.html"]
    )
    def test_the_forms_are_marked(self, template):
        source = (
            Path(settings.SRC_DIR) / "core/templates/admin" / template
        ).read_text(encoding="utf-8")

        forms = self.FORM.findall(source)

        assert len(forms) == source.count("<form") > 0
        assert all("data-submit-once" in form for form in forms)

    def test_both_pages_load_the_script(self, person):
        for response in (
            person.browser().get(page_url()),
            Client().get(reverse("admin:login"), follow=True),
        ):
            assert "admin/js/staff_login.js" in response.content.decode()
