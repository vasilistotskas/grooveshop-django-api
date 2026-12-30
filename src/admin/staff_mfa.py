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

What a person has proven is held in the SESSION (``Pending``), never by
posting it again. Two things run on it:

- **The sign-in**: the password step, then the ``code`` step (enrolled) or
  the ``enrol`` step followed by the ``recovery`` step (not enrolled yet). A
  correct enrolment code activates the authenticator and shows the recovery
  codes ONCE; confirming them completes the same sign-in, because both
  factors were proven in this session.
- **A change by a signed-in person** (``admin.staff_mfa_page``): a code, then
  the same ``enrol`` step for another app, or the ``new_codes`` step for new
  recovery codes, and the same ``recovery`` step.

A proof stands for the password and the authenticator rows it was given
against (``Pending.stands_for``), so whatever changes either ends every
other proof under way. An app that is connected, replaced or removed also
ends the account's other sessions, its staff tokens and the AI apps connected
with it (``_end_sign_ins``).

The staff token endpoint (``tenant.staff_api``) asks the same factor,
through ``verify_second_factor``, with the same failure count;
it does not enrol (the QR step belongs to the admin login), so an account
with no authenticator is refused there until it has signed in to the admin
once.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any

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
from django.utils import timezone
from django.utils.crypto import constant_time_compare, get_random_string
from django_tenants import utils as tenant_utils
from django_tenants.utils import get_public_schema_name, schema_context

from admin import address, staff_access
from core.authenticator_secrets import AuthenticatorUnreadable
from tenant import celery as tenant_celery
from tenant import staff_login_limits, tasks
from tenant.enum import StaffMfaChange
from tenant.models import Tenant, UserTenantMembership

logger = logging.getLogger(__name__)

#: The session key holding the secret of an enrolment in progress, with the
#: user it is for.
ENROLMENT_SESSION_KEY = "staff_mfa.enrolment"

#: The session key holding the sign-in in progress: who proved their
#: password, which step is next, and when that step began.
#:
#: The number is the shape of the state under it (``_store_pending``). Give
#: this key and the next a new one whenever the state's keys or their meaning
#: change: while a release rolls out, pods of both serve one session, and
#: under another name each finds nothing of the other's and asks for the
#: password again.
PENDING_SESSION_KEY = "staff_mfa.pending_sign_in.2"

#: The session key holding a signed-in person's change in progress: who
#: proved their second factor, and the same. The same shape, and the same
#: number.
CHANGE_SESSION_KEY = "staff_mfa.pending_change.2"

#: Wrong codes allowed per user before further attempts are refused, and how
#: long the refusal lasts. The password is already known at this point, so
#: the code is the only thing left to guess.
MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60

#: Tries at the first code of an app being connected. The page shows that app's
#: secret, so nothing is guessed here and the count only bounds the load: it is
#: apart from ``MAX_FAILURES``, and its window is short, so that mistyping never
#: outlasts the proof (``STAFF_MFA_PENDING_SIGN_IN_SECONDS``) that led here,
#: which may have cost a recovery code.
MAX_SETUP_TRIES = 10
SETUP_WINDOW_SECONDS = 60

#: With this many unused recovery codes or fewer, the page says so.
FEW_RECOVERY_CODES = 3

_APP = (Authenticator.Type.TOTP,)
_APP_OR_RECOVERY_CODE = (
    Authenticator.Type.TOTP,
    Authenticator.Type.RECOVERY_CODES,
)


class Step(StrEnum):
    """The steps of the admin sign-in, in the order a user meets them, and
    ``new_codes``, which only a change has."""

    PASSWORD = "password"
    CODE = "code"
    ENROL = "enrol"
    NEW_CODES = "new_codes"
    RECOVERY = "recovery"


@dataclass(frozen=True)
class Pending:
    """What a person has proven in this session, and the step they are at."""

    #: What it is for: ``PENDING_SESSION_KEY`` or ``CHANGE_SESSION_KEY``.
    session_key: str
    user_id: int
    step: Step
    #: Django's hash of the password that was proven
    #: (``get_session_auth_hash``).
    auth_hash: str
    #: The ids of the authenticator rows the account had then.
    authenticators: tuple[int, ...]

    def stands_for(self, user) -> bool:
        """Whether what was proven is still *user*'s: a password changed or
        reset since then ends it, as it ends a session, and so does another
        app or other recovery codes."""
        return (
            self.user_id == user.pk
            and constant_time_compare(
                self.auth_hash, user.get_session_auth_hash()
            )
            and self.authenticators == _authenticator_ids(user)
        )


def _public():
    return schema_context(get_public_schema_name())


def _rows(user):
    return Authenticator.objects.filter(
        user_id=user.pk, type__in=_APP_OR_RECOVERY_CODE
    )


def _authenticator_ids(user) -> tuple[int, ...]:
    with _public():
        return tuple(_rows(user).order_by("pk").values_list("pk", flat=True))


def is_enrolled(user) -> bool:
    with _public():
        return Authenticator.objects.filter(
            user_id=user.pk, type=Authenticator.Type.TOTP
        ).exists()


def hold_account(user) -> bool:
    """Lock the account's row until the caller's transaction ends, and say
    whether *user*, read before the lock, still signs in the same way: False
    once a password or an authenticator app changed in between, or the
    account is gone."""
    with _public():
        held = (
            get_user_model()
            .objects.select_for_update(no_key=True)
            .filter(pk=user.pk)
            .first()
        )
    return held is not None and constant_time_compare(
        user.get_session_auth_hash(), held.get_session_auth_hash()
    )


@dataclass(frozen=True)
class Overview:
    """What the person's own page shows of their second factor."""

    connected_at: datetime
    codes_left: int

    @property
    def few_codes(self) -> bool:
        return self.codes_left <= FEW_RECOVERY_CODES


def overview(user) -> Overview | None:
    """``None`` for an account with no authenticator app."""
    # The codes are decrypted inside too: a row no key opens is named with the
    # schema bound then (``core.adapter.MFAAdapter.decrypt``).
    with _public():
        rows = {row.type: row for row in _rows(user)}
        app = rows.get(Authenticator.Type.TOTP)
        if app is None:
            return None
        codes = rows.get(Authenticator.Type.RECOVERY_CODES)
        return Overview(
            connected_at=app.created_at,
            codes_left=len(codes.wrap().get_unused_codes()) if codes else 0,
        )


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


def _register_setup_try(user) -> None:
    """``register_attempt`` for the first code of an app being connected."""
    with staff_login_limits.refuse_when_cache_is_down():
        tries = staff_login_limits.count(
            f"global:strict:staff_mfa.setup_tries:{user.pk}",
            SETUP_WINDOW_SECONDS,
        )
    if tries > MAX_SETUP_TRIES:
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


class ProofSpent(SecondFactorRefused):
    """What was proven no longer stands: the password, the app or the
    recovery codes changed meanwhile, in this browser or in another."""


def verify_code(user, code: str, types: Collection[str]) -> bool:
    """Whether *code* is good for an authenticator of *user* of one of
    *types*: a current code of the app, or an unused recovery code (which is
    spent by being used).

    The account is held, so a code is never judged against a row that a
    change is replacing at that moment.

    A TOTP code is checked against allauth's replay record, a strict cache
    key: with Redis unreachable that raises ``StaffLoginUnavailable``, the
    sign-in's own refusal, rather than an uncoded 500.

    A row no key opens does not stand in the way of the account's other one:
    a code that is good for that one is accepted. When none accepts,
    ``StaffLoginUnavailable`` is raised, since the code may be right for the
    row that cannot be read. The attempt stays counted: given back, it would
    leave the other row open to guessing without a limit."""
    code = _typed(code)
    if not code:
        return False
    with (
        _public(),
        staff_login_limits.refuse_when_cache_is_down(),
        transaction.atomic(),
    ):
        hold_account(user)
        unreadable = False
        for authenticator in _rows(user).filter(type__in=types):
            try:
                valid = authenticator.wrap().validate_code(code)
            except AuthenticatorUnreadable:
                unreadable = True
                continue
            if valid:
                authenticator.record_usage()
                return True
        if unreadable:
            raise staff_login_limits.StaffLoginUnavailable
    return False


def _typed(code: str) -> str:
    return (code or "").strip().replace(" ", "")


def verify_second_factor(user, code: str) -> None:
    """Accept *code*, of the app or a recovery code, for *user* or raise
    ``SecondFactorRefused``.

    The one check behind both ways in (the admin login's ``code`` step and
    the staff token endpoint) and behind connecting another app: the attempt
    is counted first, then the code is checked, and a right one clears the
    count.
    """
    _accept(user, code, _APP_OR_RECOVERY_CODE)


def verify_app_code(user, code: str) -> None:
    """``verify_second_factor`` for a code of the app alone.

    New recovery codes ask for it: a recovery code is what a person has when
    the app is gone, and one of them that bought ten more would never run
    out. Whoever has no app left connects another one, which brings new
    recovery codes along. A recovery code typed here is refused unspent."""
    _accept(user, code, _APP)


def _accept(user, code: str, types: Collection[str]) -> None:
    register_attempt(user)
    if not verify_code(user, code, types):
        raise _wrong(user)
    clear_failures(user)


def _wrong(user) -> SecondFactorWrong:
    logger.warning("Wrong staff MFA code", extra={"user_id": user.pk})
    return SecondFactorWrong()


@dataclass(frozen=True)
class Enrolment:
    secret: str = field(repr=False)
    url: str = field(repr=False)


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


def complete_enrolment(
    request, user, code: str, pending: Pending
) -> tuple[int, ...]:
    """Connect the app of the enrolment in progress when *code* is its code,
    with new recovery codes, or raise ``SecondFactorRefused``. Answers with
    the rows it made, read while the account is held: another change may
    follow at once (``show_recovery_codes``).

    The app and the recovery codes the account had stop here, in the same
    transaction and not before, and with them every sign-in they opened
    (``_end_sign_ins``). Of several enrolments under way one goes through:
    the others find their proof spent (``ProofSpent``). A sign-in proves the
    password alone, but reaches this step only for an account with no app,
    and its proof ends when the account gets one."""
    _register_setup_try(user)
    state = request.session.get(ENROLMENT_SESSION_KEY)
    if not state or state.get("user_id") != user.pk:
        raise ProofSpent
    secret = state["secret"]
    code = _typed(code)
    if not validate_totp_code(secret, code):
        raise _wrong(user)
    with (
        _public(),
        staff_login_limits.refuse_when_cache_is_down(),
        transaction.atomic(),
    ):
        if not (hold_account(user) and pending.stands_for(user)):
            raise ProofSpent
        replaced = is_enrolled(user)
        _rows(user).delete()
        # The code that enrolled is spent: it cannot also log in (a replay
        # record in the cache; ``StaffLoginUnavailable`` when it cannot be
        # written, and the activation is rolled back).
        TOTP.activate(user, secret).validate_code(code)
        _renew_recovery_codes(user)
        stamp = _end_sign_ins(user)
        # Here, so that a cache that fails takes the activation back too:
        # after it, the codes of a set-up authenticator were never shown.
        clear_failures(user)
        made = _authenticator_ids(user)
    user.security_stamp = stamp
    request.session.pop(ENROLMENT_SESSION_KEY, None)
    _record(
        user,
        StaffMfaChange.REPLACED if replaced else StaffMfaChange.CONNECTED,
        address.of_request(request),
    )
    return made


def make_recovery_codes(request, user) -> tuple[int, ...]:
    """Ten new recovery codes in place of the ones *user* had, which end;
    answers with the account's rows. The caller holds the account and has
    read, since, a proof that stands."""
    with _public(), transaction.atomic():
        _renew_recovery_codes(user)
        made = _authenticator_ids(user)
    _record(user, StaffMfaChange.NEW_CODES, address.of_request(request))
    return made


def _renew_recovery_codes(user) -> None:
    # allauth's ``activate`` hands back the row there is, used codes included.
    _rows(user).filter(type=Authenticator.Type.RECOVERY_CODES).delete()
    RecoveryCodes.activate(user)


def unused_recovery_codes(user, pending: Pending) -> tuple[str, ...]:
    """The recovery codes *pending* may show, as far as they still work: read
    from their row through allauth, which is the one place they are kept. Only
    from the row there was when it moved to that step: codes made since,
    even while this page is drawn, are another browser's. They are decrypted
    in ``public`` too, as in ``overview``."""
    with _public():
        row = (
            _rows(user)
            .filter(
                type=Authenticator.Type.RECOVERY_CODES,
                pk__in=pending.authenticators,
            )
            .first()
        )
        return tuple(row.wrap().get_unused_codes()) if row else ()


def _end_sign_ins(user) -> str:
    """End what the account's former second factor opened: every session, on
    every host, every staff token and every AI app the person connected.
    Returns the new stamp, for the session in use.

    The stamp alone ends the sessions and the AI apps: it is a part of the
    hash both are checked against on every use (allauth's
    ``Token.check_user_auth_hash``). The AI apps' tokens go too, for one that
    carries no hash and so that none is left to look connected."""
    stamp = get_random_string(32)
    get_user_model().objects.filter(pk=user.pk).update(security_stamp=stamp)
    staff_access.end_tokens(user)
    return stamp


def _record(user, change: StaffMfaChange, admin: address.AdminAddress) -> None:
    """Log the change and queue the email that tells the person, once the
    change commits; a mail that cannot be queued or sent undoes nothing.

    The log, not the admin's history: that table is each store's own, where
    the account's number may be a shopper's."""
    logger.info(
        "Staff second factor changed",
        extra={"user_id": user.pk, "change": str(change)},
    )
    tenant_celery.dispatch_on_commit(
        tasks.send_staff_mfa_changed_email,
        kwargs={
            "user_id": user.pk,
            "change": str(change),
            "changed_at": timezone.now().isoformat(),
            **admin,
        },
    )


def reset(user) -> int:
    """Remove every authenticator of *user*, and what they opened
    (``_end_sign_ins``); the next login enrols again. Returns how many rows
    went. The person is told by email, as for a change of their own."""
    with _public(), transaction.atomic():
        hold_account(user)
        deleted, _ = Authenticator.objects.filter(user_id=user.pk).delete()
        if deleted:
            _end_sign_ins(user)
        clear_failures(user)
    if deleted:
        store = _own_store(user)
        with tenant_utils.tenant_context(store) if store else _public():
            _record(user, StaffMfaChange.REMOVED, address.of_bound_store())
    return deleted


def _own_store(user) -> Tenant | None:
    """The store whose admin the person signs in to, for an email no request
    asked for: the first they joined that is open (every role opens its
    store's admin). ``None`` for a superuser, whose admin is the platform's,
    and for someone in no store."""
    if user.is_superuser:
        return None
    with _public():
        membership = (
            UserTenantMembership.objects.filter(
                user=user, is_active=True, tenant__in=Tenant.objects.active()
            )
            .select_related("tenant")
            .order_by("pk")
            .first()
        )
    return membership.tenant if membership else None


def begin_pending(request, user) -> Pending:
    """Start the second-factor steps for *user*, who has proved their
    password. Whatever sign-in was pending before (another user's, or an
    earlier attempt) is gone."""
    return _begin(
        request,
        PENDING_SESSION_KEY,
        user,
        Step.CODE if is_enrolled(user) else Step.ENROL,
    )


def begin_change(request, user, step: Step) -> Pending:
    """Start a change by *user*, who is signed in and has just proved their
    second factor: ``enrol`` for another app, ``new_codes`` for new recovery
    codes."""
    return _begin(request, CHANGE_SESSION_KEY, user, step)


def _begin(request, session_key: str, user, step: Step) -> Pending:
    """The session gets a new key, as at a login: what follows (a secret, the
    recovery codes) belongs to the browser that gave the proof alone, and not
    to a copy of its cookie."""
    clear_pending(request, session_key)
    request.session.cycle_key()
    return _store_pending(
        request,
        Pending(
            session_key=session_key,
            user_id=user.pk,
            step=step,
            auth_hash=user.get_session_auth_hash(),
            authenticators=_authenticator_ids(user),
        ),
    )


def show_recovery_codes(
    request, pending: Pending, user, made: tuple[int, ...]
) -> Pending:
    """Move to the ``recovery`` step after a change, on the rows it *made*,
    and restart the time limit. The session holds that the codes may be
    shown, never the codes."""
    return _store_pending(
        request,
        replace(
            pending,
            step=Step.RECOVERY,
            auth_hash=user.get_session_auth_hash(),
            authenticators=made,
        ),
    )


def _store_pending(request, pending: Pending) -> Pending:
    request.session[pending.session_key] = {
        "user_id": pending.user_id,
        "step": str(pending.step),
        "auth_hash": pending.auth_hash,
        "authenticators": list(pending.authenticators),
        "issued_at": time.time(),
    }
    return pending


def get_pending(request, session_key: str) -> Pending | None:
    """What is in progress under *session_key*, or ``None`` when there is
    nothing or its time (``STAFF_MFA_PENDING_SIGN_IN_SECONDS``) ran out, in
    which case it is removed."""
    state: dict[str, Any] | None = request.session.get(session_key)
    if not state:
        return None
    age = time.time() - state["issued_at"]
    if not 0 <= age <= settings.STAFF_MFA_PENDING_SIGN_IN_SECONDS:
        clear_pending(request, session_key)
        return None
    return Pending(
        session_key=session_key,
        user_id=state["user_id"],
        step=Step(state["step"]),
        auth_hash=state["auth_hash"],
        authenticators=tuple(state["authenticators"]),
    )


def clear_pending(request, session_key: str) -> None:
    """End what is in progress under *session_key*, and the enrolment secret
    that went with it: nothing of it can be replayed afterwards."""
    request.session.pop(session_key, None)
    request.session.pop(ENROLMENT_SESSION_KEY, None)
