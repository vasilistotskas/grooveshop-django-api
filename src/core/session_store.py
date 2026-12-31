"""The session engine (``SESSION_ENGINE``): Django's ``db``, with the account
held whenever the row of a signed-in session goes.

There is no copy in the cache: a session is its row. A request that saves one
writes what it read over the row, and with a copy that could be what the row
held before another request's change.

Sync only: nothing here loads a session through its async methods.
"""

from __future__ import annotations

from django import db
from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
    get_user_model,
)
from django.contrib.sessions.backends.base import SessionBase, UpdateError
from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.core.exceptions import ObjectNotUpdated
from django.db import transaction
from django.dispatch import Signal
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django_tenants import utils as tenant_utils
from django_tenants.utils import get_public_schema_name

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH

#: The row of a signed-in session is about to go, for one under a new key or
#: for good, and nothing of it is locked yet: a receiver locks here what comes
#: before a session's row in the order every path keeps
#: (``user.services.logins``). Argument: ``session``.
session_row_changing = Signal()

#: A signed-in session goes on under a new key: a staff member's
#: (``SessionStore.cycle_key``). Whatever names a session by its key moves it in
#: a receiver of this signal, in the same transaction. Arguments: ``session``
#: (under the new key) and ``former`` (the key before).
session_key_changed = Signal()


def account_schema(session: SessionBase) -> str:
    """The schema with the account that *session* signs in: staff's is in
    ``public``, whichever store their session is in."""
    if session[BACKEND_SESSION_KEY] == PLATFORM_STAFF_BACKEND_PATH:
        return get_public_schema_name()
    return db.connection.schema_name


class SessionStore(DBStore):
    #: Django checked the session against a former secret key, and puts the
    #: hash that goes with the new one in it.
    _hash_renewed = False

    def hold_row(self) -> bool:
        """Lock the session's row until the caller's transaction ends and
        read it again: what another request with the same cookie saved in the
        meantime counts, not what this one loaded. Of this one's only the hash
        that goes with a new secret key is kept. False when the row is gone
        (signed out, or under a new key); the loaded data then stays, because
        an emptied session makes the answer delete the browser's cookie,
        which may be the new key by now, and there is nothing to save."""
        row = (
            self.model.objects.select_for_update()
            .filter(
                session_key=self.session_key, expire_date__gt=timezone.now()
            )
            .first()
        )
        if row is None:
            self.modified = False
            return False
        renewed = self[HASH_SESSION_KEY] if self._hash_renewed else None
        self._session_cache = self.decode(row.session_data)
        if renewed is not None:
            self[HASH_SESSION_KEY] = renewed
        return True

    @transaction.atomic
    def cycle_key(self):
        """A session that signs somebody in gets a new key when they changed
        what signs them in, so that a copy of their cookie is left behind: a
        staff member's own password, or their second factor. A customer's never
        does; a new password ends it. What the session was given goes on with
        it (``session_key_changed``), committed together with the new row.

        Django asks for one too when it finds that the secret key was replaced.
        The key is random and signed with nothing, so it stays, and only the new
        hash that Django puts in the session is saved, with the answer. That is
        an ``UPDATE`` of the row, which brings back no session that ended."""
        if SESSION_KEY not in self:
            super().cycle_key()
            return
        if self._hash_is_of_a_former_secret():
            self._hash_renewed = True
            return
        former = self.session_key
        session_row_changing.send(sender=type(self), session=self)
        if former is not None and not self.exists(former):
            # Ended while this waited for the account.
            super().flush()
            return
        super().cycle_key()
        session_key_changed.send(sender=type(self), session=self, former=former)

    def _hash_is_of_a_former_secret(self) -> bool:
        """Whether the session was checked against ``SECRET_KEY_FALLBACKS``, and
        is of the password the account has now."""
        if not settings.SECRET_KEY_FALLBACKS:
            return False
        with tenant_utils.schema_context(account_schema(self)):
            account = (
                get_user_model().objects.filter(pk=self[SESSION_KEY]).first()
            )
        return account is not None and any(
            constant_time_compare(self.get(HASH_SESSION_KEY, ""), former)
            for former in account.get_session_auth_fallback_hash()
        )

    @transaction.atomic
    def flush(self):
        if SESSION_KEY in self:
            session_row_changing.send(sender=type(self), session=self)
        super().flush()

    def save(self, must_create=False):
        """Django raises ``UpdateError`` for any fault of the database. Here
        it says one thing, that the session's row is gone: another fault is
        raised as it is, since it ended nothing."""
        try:
            super().save(must_create)
        except UpdateError as error:
            fault = error.__context__
            if fault is None or isinstance(fault, ObjectNotUpdated):
                raise
            raise fault from fault.__cause__
