"""The second factor of every staff sign-in.

A staff account reaches a store's orders and customers, and a platform
superuser reaches every store's, so a password alone opens neither. The
admin login form (``admin.forms.PlatformAdminAuthenticationForm``) asks
everyone it signs in for an authenticator code (TOTP) or a recovery code
after the password: a store's Owner, Admin and Staff, and the platform's
superusers. There is no account and no setting it skips.

Everything cryptographic is allauth's own (``allauth.mfa``): the TOTP
secret, code validation, replay protection and the recovery codes. This
module only carries the steps and the enrolment, because
the admin login has no allauth login flow to hang them on. Platform identities live in the public schema, so the
authenticator rows are read and written there (``allauth.mfa`` is in
``SHARED_APPS`` too).

The sign-in is a few steps held in the SESSION (``PendingSignIn``), never by
posting the password again: the password step, then the ``code`` step (enrolled) or the ``enrol`` step followed by the ``recovery``
step (not enrolled yet). A correct enrolment code activates the
authenticator and shows the recovery codes ONCE; confirming them completes
the same sign-in, because both factors were proven in this session.

The staff token endpoint (``tenant.staff_api``) asks the same factor,
through ``verify_second_factor``, with the same failure count;
it does not enrol (the QR step belongs to the admin login), so an account
with no authenticator is refused there until it has signed in to the admin
once.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from enum import StrEnum

from allauth.mfa.adapter import get_adapter
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import (
    TOTP,
    generate_totp_secret,
    validate_totp_code,
)
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.utils.crypto import constant_time_compare
from django_tenants.utils import get_public_schema_name, schema_context

from tenant import staff_login_limits

logger = logging.getLogger(__name__)

#: The session key holding the secret of an enrolment in progress, with the
#: user it is for.
ENROLMENT_SESSION_KEY = "staff_mfa.enrolment"

#: The session key holding the sign-in in progress: who proved their
#: password, which step is next, and when that step began.
PENDING_SESSION_KEY = "staff_mfa.pending_sign_in"

#: Wrong codes allowed per user before further attempts are refused, and how
#: long the refusal lasts. The password is already known at this point, so
#: the code is the only thing left to guess.
MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60


class Step(StrEnum):
    """The steps of the admin sign-in, in the order a user meets them."""

    PASSWORD = "password"
    CODE = "code"
    ENROL = "enrol"
    RECOVERY = "recovery"


@dataclass(frozen=True)
class PendingSignIn:
    user_id: int
    step: Step
    #: Django's hash of the password that was proven
    #: (``get_session_auth_hash``).
    auth_hash: str
    recovery_codes: tuple[str, ...] = ()

    def proven_by(self, user) -> bool:
        """Whether the password that began the sign-in is still *user*'s: a
        password changed or reset since then ends it, as it ends a session."""
        return constant_time_compare(
            self.auth_hash, user.get_session_auth_hash()
        )


def _public():
    return schema_context(get_public_schema_name())


def is_enrolled(user) -> bool:
    with _public():
        return Authenticator.objects.filter(
            user_id=user.pk, type=Authenticator.Type.TOTP
        ).exists()


def _failures_key(user) -> str:
    # ``global:`` (staff are public identities, so a store host must not get
    # an allowance of its own) and ``strict:`` (a cache that cannot count
    # must stop the sign-in, not lift the lockout).
    return f"global:strict:staff_mfa.failures:{user.pk}"


def register_attempt(user) -> None:
    """Count one attempt and raise ``SecondFactorLocked`` when it is over
    ``MAX_FAILURES``, before the code is looked at (counting afterwards would
    let every request in flight read a count below the limit)."""
    with staff_login_limits.refuse_when_cache_is_down():
        attempt = staff_login_limits.count(_failures_key(user), LOCKOUT_SECONDS)
    if attempt > MAX_FAILURES:
        raise SecondFactorLocked


def clear_failures(user) -> None:
    with staff_login_limits.refuse_when_cache_is_down():
        cache.delete(_failures_key(user))


class SecondFactorRefused(Exception):
    """The second factor was not accepted; the subclass says why."""


class SecondFactorLocked(SecondFactorRefused):
    """Too many wrong codes: even a right one is refused for a while."""


class SecondFactorWrong(SecondFactorRefused):
    """The code is not a current authenticator or unused recovery code."""


class AlreadyEnrolled(SecondFactorRefused):
    """The account got its authenticator in another sign-in meanwhile."""


def verify_code(user, code: str) -> bool:
    """Whether *code* is a current authenticator code or an unused recovery
    code of *user* (a recovery code is spent by being used).

    A TOTP code is checked against allauth's replay record, a strict cache
    key: with Redis unreachable that raises ``StaffLoginUnavailable``, the
    sign-in's own refusal, rather than an uncoded 500."""
    code = (code or "").strip().replace(" ", "")
    if not code:
        return False
    with _public(), staff_login_limits.refuse_when_cache_is_down():
        for authenticator in Authenticator.objects.filter(
            user_id=user.pk,
            type__in=(
                Authenticator.Type.TOTP,
                Authenticator.Type.RECOVERY_CODES,
            ),
        ):
            if authenticator.wrap().validate_code(code):
                authenticator.record_usage()
                return True
    return False


def verify_second_factor(user, code: str) -> None:
    """Accept *code* for *user* or raise ``SecondFactorRefused``.

    The one check behind both ways in (the admin login's ``code`` step and
    the staff token endpoint): the attempt is counted first, then the code
    is checked, and a right one clears the count.
    """
    register_attempt(user)
    if not verify_code(user, code):
        logger.warning("Wrong staff MFA code", extra={"user_id": user.pk})
        raise SecondFactorWrong
    clear_failures(user)


@dataclass(frozen=True)
class Enrolment:
    secret: str
    url: str


def begin_enrolment(request, user) -> Enrolment:
    """The secret of the enrolment in progress for *user*, made on the first
    call and kept in the session so a second submit checks the same one."""
    state = request.session.get(ENROLMENT_SESSION_KEY)
    if not state or state.get("user_id") != user.pk:
        state = {"user_id": user.pk, "secret": generate_totp_secret()}
        request.session[ENROLMENT_SESSION_KEY] = state
    return Enrolment(
        secret=state["secret"],
        url=get_adapter().build_totp_url(user, state["secret"]),
    )


def complete_enrolment(request, user, code: str) -> list[str] | None:
    """Activate the authenticator when *code* matches the secret of the
    enrolment in progress, and return the recovery codes (shown once);
    ``None`` for a wrong code. The first enrolment of an account stands:
    another one that was under way raises ``AlreadyEnrolled``."""
    state = request.session.get(ENROLMENT_SESSION_KEY)
    if not state or state.get("user_id") != user.pk:
        return None
    secret = state["secret"]
    if not validate_totp_code(secret, (code or "").strip().replace(" ", "")):
        return None
    with (
        _public(),
        staff_login_limits.refuse_when_cache_is_down(),
        transaction.atomic(),
    ):
        # One enrolment of an account at a time.
        get_user_model().objects.select_for_update().get(pk=user.pk)
        if is_enrolled(user):
            raise AlreadyEnrolled
        # The code that enrolled is spent: it cannot also log in (a replay
        # record in the cache; ``StaffLoginUnavailable`` when it cannot be
        # written, and the activation is rolled back).
        TOTP.activate(user, secret).validate_code(code.strip().replace(" ", ""))
        recovery = RecoveryCodes.activate(user)
        codes = recovery.generate_codes()
        # Here, so that a cache that fails takes the activation back too:
        # after it, the codes of a set-up authenticator were never shown.
        clear_failures(user)
    request.session.pop(ENROLMENT_SESSION_KEY, None)
    return codes


def reset(user) -> int:
    """Remove every authenticator of *user*; the next login enrols again.
    Returns how many rows went."""
    with _public():
        deleted, _ = Authenticator.objects.filter(user_id=user.pk).delete()
    clear_failures(user)
    return deleted


def begin_pending(request, user) -> PendingSignIn:
    """Start the second-factor steps for *user*, who has proved their
    password. Whatever sign-in was pending before (another user's, or an
    earlier attempt) is gone, and the session gets a new key, as at a login:
    what follows belongs to the browser that sent the password alone."""
    clear_pending(request)
    request.session.cycle_key()
    return _store_pending(
        request,
        PendingSignIn(
            user_id=user.pk,
            step=Step.CODE if is_enrolled(user) else Step.ENROL,
            auth_hash=user.get_session_auth_hash(),
        ),
    )


def advance_pending(
    request, pending: PendingSignIn, step: Step, recovery_codes=()
) -> PendingSignIn:
    """Move the sign-in to *step* and restart its time limit."""
    return _store_pending(
        request,
        replace(pending, step=step, recovery_codes=tuple(recovery_codes)),
    )


def _store_pending(request, pending: PendingSignIn) -> PendingSignIn:
    request.session[PENDING_SESSION_KEY] = {
        "user_id": pending.user_id,
        "step": str(pending.step),
        "auth_hash": pending.auth_hash,
        "issued_at": time.time(),
        "recovery_codes": list(pending.recovery_codes),
    }
    return pending


def get_pending(request) -> PendingSignIn | None:
    """The sign-in in progress, or ``None`` when there is none or its time
    (``STAFF_MFA_PENDING_SIGN_IN_SECONDS``) ran out, in which case it is
    removed."""
    state = request.session.get(PENDING_SESSION_KEY)
    if not state:
        return None
    age = time.time() - state["issued_at"]
    if not 0 <= age <= settings.STAFF_MFA_PENDING_SIGN_IN_SECONDS:
        clear_pending(request)
        return None
    return PendingSignIn(
        user_id=state["user_id"],
        step=Step(state["step"]),
        auth_hash=state["auth_hash"],
        recovery_codes=tuple(state["recovery_codes"]),
    )


def clear_pending(request) -> None:
    """End the sign-in in progress, and the enrolment secret that went
    with it: nothing of it can be replayed afterwards."""
    request.session.pop(PENDING_SESSION_KEY, None)
    request.session.pop(ENROLMENT_SESSION_KEY, None)
