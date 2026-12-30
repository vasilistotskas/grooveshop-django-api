"""Attempts are counted, before they are judged, at every staff sign-in.

allauth's limiter covers ``/_allauth/`` only, so the Django admin login and
the staff token endpoint were open to unlimited guessing. The count lives in
``tenant.staff_login_limits`` and both entry points reach it through
``PlatformStaffBackend.authenticate_staff``.
"""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import pytest
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth.backends import ModelBackend
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.urls import reverse
from django_tenants.utils import schema_context
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIClient

from admin.password_reset import StaffSetPasswordForm
from admin.staff_mfa import Step
from tenant.auth_backends import PlatformStaffBackend
from tenant.models import PlatformStaffToken
from tenant.staff_login_limits import StaffLoginLocked
from user.factories.account import UserAccountFactory

PASSWORD = "S3cure-passw0rd!"
TOKEN_LOGIN = "/api/v1/platform/auth/login"
LIMITS = {
    "MAX_FAILURES_PER_ACCOUNT_ADDRESS": 3,
    "MAX_FAILURES_PER_ACCOUNT": 8,
    "MAX_FAILURES_PER_IP": 6,
    "WINDOW_SECONDS": 900,
}
PAIR = LIMITS["MAX_FAILURES_PER_ACCOUNT_ADDRESS"]
CEILING = LIMITS["MAX_FAILURES_PER_ACCOUNT"]
PER_IP = LIMITS["MAX_FAILURES_PER_IP"]

pytestmark = [
    pytest.mark.urls("tenant.urls_public"),
    pytest.mark.django_db,
    pytest.mark.assert_english,
]


SECRET = "edge-proof-secret"


@pytest.fixture(autouse=True)
def _limits(settings):
    settings.STAFF_LOGIN_LIMITS = LIMITS
    settings.ORIGIN_VERIFY_SECRET = SECRET


def _edge(ip):
    """Headers of a request that came through our Cloudflare zone."""
    return {"HTTP_X_ORIGIN_VERIFY": SECRET, "HTTP_CF_CONNECTING_IP": ip}


def _staff(**kwargs):
    user = UserAccountFactory(num_addresses=0, is_staff=True, **kwargs)
    user.set_password(PASSWORD)
    user.save()
    return user


def _admin_login(email, password, ip="10.0.0.1", proof=True):
    headers = _edge(ip) if proof else {}
    return Client(REMOTE_ADDR=ip, **headers).post(
        reverse("admin:login"),
        {"step": "password", "username": email, "password": password},
    )


def _token_login(email, password, ip="10.0.0.1", proof=True):
    headers = _edge(ip) if proof else {}
    return APIClient(REMOTE_ADDR=ip, **headers).post(
        TOKEN_LOGIN, {"email": email, "password": password}
    )


def _password_accepted(response) -> bool:
    """The sign-in moved on to the second factor (no account here has an
    authenticator yet, so to setting one up)."""
    return response.context["form"].step is Step.ENROL


class TestAdminLogin:
    def test_the_right_password_is_refused_once_the_pair_is_locked(self):
        user = _staff()
        for _attempt in range(PAIR):
            assert not _password_accepted(_admin_login(user.email, "wrong"))

        response = _admin_login(user.email, PASSWORD)

        assert not _password_accepted(response)
        assert response.context["form"].errors

    def test_a_locked_unknown_account_answers_like_a_known_one(self):
        known = _staff()
        for _attempt in range(PAIR):
            _admin_login(known.email, "wrong")
            _admin_login("nobody@example.com", "wrong")

        known_errors = (
            _admin_login(known.email, PASSWORD).context["form"].errors
        )
        unknown_errors = (
            _admin_login("nobody@example.com", PASSWORD).context["form"].errors
        )

        assert known_errors.as_data() == unknown_errors.as_data()

    def test_a_success_clears_the_count(self):
        user = _staff()
        for _attempt in range(PAIR - 1):
            _admin_login(user.email, "wrong")
        assert _password_accepted(_admin_login(user.email, PASSWORD))

        for _attempt in range(PAIR - 1):
            _admin_login(user.email, "wrong")

        assert _password_accepted(_admin_login(user.email, PASSWORD))


class TestTokenLogin:
    def test_the_right_password_is_refused_once_the_pair_is_locked(self):
        user = _staff()
        for _attempt in range(PAIR):
            assert _token_login(user.email, "wrong").status_code == 401

        response = _token_login(user.email, PASSWORD)

        assert response.status_code == 429
        assert response.data["code"] == "login_locked"

    def test_the_two_entry_points_share_one_count(self):
        user = _staff()
        for _attempt in range(PAIR - 1):
            _admin_login(user.email, "wrong")
        _token_login(user.email, "wrong")

        assert not _password_accepted(_admin_login(user.email, PASSWORD))


class TestLockIsNotADenialOfService:
    def test_another_address_still_signs_in_to_a_locked_account(self):
        user = _staff()
        for _attempt in range(PAIR):
            _admin_login(user.email, "wrong", ip="10.1.1.1")
        assert not _password_accepted(
            _admin_login(user.email, PASSWORD, ip="10.1.1.1")
        )

        assert _password_accepted(
            _admin_login(user.email, PASSWORD, ip="10.2.2.2")
        )

    def test_the_account_ceiling_locks_everyone_once_exceeded(self):
        user = _staff()
        for index in range(CEILING):
            _admin_login(user.email, "wrong", ip=f"10.3.{index}.1")

        assert not _password_accepted(
            _admin_login(user.email, PASSWORD, ip="10.4.4.4")
        )

    def test_without_edge_proof_only_the_ceiling_applies(self):
        user = _staff()
        for _attempt in range(PAIR + 1):
            _admin_login(user.email, "wrong", proof=False)
        assert _password_accepted(
            _admin_login(user.email, PASSWORD, proof=False)
        )

        for _attempt in range(CEILING):
            _admin_login(user.email, "wrong", proof=False)

        assert not _password_accepted(
            _admin_login(user.email, PASSWORD, proof=False)
        )


class TestAddressLimit:
    def test_one_address_failing_across_accounts_is_stopped(self):
        for user in [_staff() for _ in range(PER_IP)]:
            _admin_login(user.email, "wrong", ip="10.9.9.9")
        fresh = _staff()

        response = _admin_login(fresh.email, PASSWORD, ip="10.9.9.9")

        assert not _password_accepted(response)

    def test_without_edge_proof_no_address_is_counted(self):
        """The peer is a Cloudflare node or SNAT gateway shared by everyone
        behind it: counting it would lock every staff member out."""
        for index in range(PER_IP * 5):
            _admin_login(
                f"ghost{index}@example.com", "wrong", ip="10.5.5.5", proof=False
            )
        fresh = _staff()

        assert _password_accepted(
            _admin_login(fresh.email, PASSWORD, ip="10.5.5.5", proof=False)
        )

    def test_another_address_is_not_affected_by_it(self):
        for user in [_staff() for _ in range(PER_IP)]:
            _admin_login(user.email, "wrong", ip="10.9.9.9")
        fresh = _staff()

        assert _password_accepted(
            _admin_login(fresh.email, PASSWORD, ip="10.8.8.8")
        )

    def test_a_locked_pair_does_not_lock_the_other_account_of_an_address(
        self,
    ):
        victim, other = _staff(), _staff()
        for _attempt in range(PAIR):
            _admin_login(victim.email, "wrong", ip="10.7.7.7")

        assert _password_accepted(
            _admin_login(other.email, PASSWORD, ip="10.7.7.7")
        )

    def test_a_success_does_not_clear_the_address_count(self):
        """Otherwise one valid login would reset a guessing run."""
        own = _staff()
        for index in range(PER_IP - 1):
            _admin_login(f"nobody{index}@example.com", "wrong", ip="10.6.6.6")
        assert _password_accepted(_admin_login(own.email, PASSWORD, "10.6.6.6"))
        _admin_login("someone@example.com", "wrong", ip="10.6.6.6")

        assert not _password_accepted(
            _admin_login(_staff().email, PASSWORD, ip="10.6.6.6")
        )

    def test_successful_sign_ins_never_spend_the_address_budget(self):
        """An office's staff signing in from one address are not guesses."""
        team = [_staff() for _ in range(PER_IP + 2)]
        for member in team:
            assert _password_accepted(
                _admin_login(member.email, PASSWORD, ip="10.4.4.4")
            )

        assert _password_accepted(
            _admin_login(team[0].email, PASSWORD, ip="10.4.4.4")
        )

    def test_an_ipv6_allocation_is_counted_as_its_64(self):
        user = _staff()
        for _attempt in range(PAIR):
            _admin_login(user.email, "wrong", ip="2001:db8:1:2::1")

        assert not _password_accepted(
            _admin_login(user.email, PASSWORD, ip="2001:db8:1:2:ffff::9")
        )
        assert _password_accepted(
            _admin_login(user.email, PASSWORD, ip="2001:db8:1:3::1")
        )

    def test_ipv4_is_counted_on_the_full_address(self):
        user = _staff()
        for _attempt in range(PAIR):
            _admin_login(user.email, "wrong", ip="192.0.2.1")

        assert _password_accepted(
            _admin_login(user.email, PASSWORD, ip="192.0.2.2")
        )


class TestBackend:
    def test_lock_raises_even_for_the_right_password(self):
        user = _staff()
        backend = PlatformStaffBackend()
        for _attempt in range(CEILING):
            assert backend.authenticate_staff(None, user.email, "wrong") is None

        with pytest.raises(StaffLoginLocked):
            backend.authenticate_staff(None, user.email, PASSWORD)

    def test_an_attempt_over_budget_never_reaches_the_password_check(self):
        """Counted first: a request in flight cannot slip a guess past the
        limit while the hash of an earlier one is still running."""
        user = _staff()
        backend = PlatformStaffBackend()
        for _attempt in range(CEILING):
            backend.authenticate_staff(None, user.email, "wrong")

        with (
            patch.object(ModelBackend, "authenticate") as check,
            pytest.raises(StaffLoginLocked),
        ):
            backend.authenticate_staff(None, user.email, PASSWORD)

        check.assert_not_called()

    def test_the_count_is_shared_by_every_store_host(self):
        """Staff are public identities: a count kept per schema would give
        every store host its own allowance."""
        user = _staff()
        backend = PlatformStaffBackend()
        for index in range(CEILING):
            schema = "public" if index % 2 else "some_store"
            with schema_context(schema):
                backend.authenticate_staff(None, user.email, "wrong")

        with schema_context("another_store"), pytest.raises(StaffLoginLocked):
            backend.authenticate_staff(None, user.email, PASSWORD)


class TestUnlocking:
    def _lock(self, user):
        for _attempt in range(PAIR):
            _admin_login(user.email, "wrong")
        assert not _password_accepted(_admin_login(user.email, PASSWORD))

    def test_a_password_reset_clears_the_account_count(self):
        user = _staff()
        self._lock(user)
        new_password = "An0ther-passw0rd!"
        form = StaffSetPasswordForm(
            user,
            {"new_password1": new_password, "new_password2": new_password},
        )
        assert form.is_valid(), form.errors
        form.save()

        assert _password_accepted(_admin_login(user.email, new_password))

    def test_a_reset_that_cannot_clear_the_lock_changes_no_password(self):
        user = _staff()
        new_password = "An0ther-passw0rd!"
        form = StaffSetPasswordForm(
            user,
            {"new_password1": new_password, "new_password2": new_password},
        )
        assert form.is_valid(), form.errors

        with (
            patch(
                "admin.password_reset.staff_login_limits.clear_account",
                side_effect=RuntimeError("cache down"),
            ),
            pytest.raises(RuntimeError),
        ):
            form.save()

        user.refresh_from_db()
        assert user.check_password(PASSWORD)

    def test_reset_staff_mfa_clears_the_account_count(self):
        user = _staff()
        self._lock(user)

        call_command("reset_staff_mfa", user.email, stdout=StringIO())

        assert _password_accepted(_admin_login(user.email, PASSWORD))


class TestCacheDown:
    """Fail closed, and say so: an outage must not lift the limits."""

    @pytest.fixture
    def cache_down(self):
        with patch(
            "tenant.staff_login_limits.cache.count_in_window",
            side_effect=RedisConnectionError("down"),
        ):
            yield

    def test_the_admin_form_shows_an_unavailable_error(self, cache_down):
        user = _staff()

        response = _admin_login(user.email, PASSWORD)

        assert not _password_accepted(response)
        assert "temporarily unavailable" in str(response.context["form"].errors)

    def test_the_token_endpoint_answers_503(self, cache_down):
        user = _staff()

        response = _token_login(user.email, PASSWORD)

        assert response.status_code == 503
        assert response.data["code"] == "staff_login_unavailable"

    def test_the_password_is_not_checked_and_one_error_is_logged(
        self, cache_down, caplog
    ):
        user = _staff()

        with patch.object(ModelBackend, "authenticate") as check:
            _token_login(user.email, PASSWORD)

        check.assert_not_called()
        errors = [
            r
            for r in caplog.records
            if r.levelname == "ERROR" and r.name == "tenant.staff_login_limits"
        ]
        assert len(errors) == 1
        assert user.email not in errors[0].getMessage()

    def test_the_token_second_factor_step_answers_503_too(self):
        user = _staff(is_superuser=True)
        with schema_context("public"):
            TOTP.activate(user, generate_totp_secret())
        real_count = __import__(
            "django.core.cache", fromlist=["cache"]
        ).cache.count_in_window

        def count(key, *args, **kwargs):
            if "staff_mfa" in key:
                raise RedisConnectionError("down")
            return real_count(key, *args, **kwargs)

        with patch(
            "tenant.staff_login_limits.cache.count_in_window", side_effect=count
        ):
            response = APIClient(**_edge("10.0.0.1")).post(
                TOKEN_LOGIN,
                {"email": user.email, "password": PASSWORD, "code": "123456"},
            )

        assert response.status_code == 503
        assert response.data["code"] == "staff_login_unavailable"

    def test_changepassword_needs_no_cache(self, cache_down):
        user = _staff()
        PlatformStaffToken.objects.create(user)
        with patch("getpass.getpass", return_value="Brand-new-passw0rd!"):
            call_command(
                "changepassword", user.email.upper(), stdout=StringIO()
            )

        user.refresh_from_db()
        assert user.check_password("Brand-new-passw0rd!")
        assert not PlatformStaffToken.objects.exists()

    @pytest.mark.parametrize(
        "typed", [("Brand-new-passw0rd!", "Another-0ne!"), ("12345", "12345")]
    )
    def test_changepassword_refuses_what_the_form_refuses(self, typed):
        user = _staff()
        PlatformStaffToken.objects.create(user)
        with (
            patch("getpass.getpass", side_effect=typed),
            pytest.raises(CommandError) as refused,
        ):
            call_command("changepassword", user.email, stdout=StringIO())

        assert "12345" not in str(refused.value)
        user.refresh_from_db()
        assert user.check_password(PASSWORD)
        assert PlatformStaffToken.objects.count() == 1

    def test_changepassword_names_an_unknown_address(self):
        with pytest.raises(CommandError, match=r"nobody@example\.com"):
            call_command("changepassword", "nobody@example.com")
