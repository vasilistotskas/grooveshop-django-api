"""The session engine (``SESSION_ENGINE``): Django's ``cached_db``, whose
cache entry never outlives its row.

Every sign-in is a row and a cache entry beside it. The requests here run in
transactions, so a row deleted in one (a sign-out, a session ended from
another) is still read by others until the commit, and a read fills the
cache. So the entry goes at the commit too, and a store that has filled the
cache looks at the row again: whichever of the two comes last removes it.

Sync only: nothing here loads a session through its async methods.
"""

from __future__ import annotations

from django import db
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.backends.base import SessionBase, UpdateError
from django.contrib.sessions.backends.cached_db import (
    SessionStore as CachedDBStore,
)
from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.core.exceptions import ObjectNotUpdated
from django.db import transaction
from django.dispatch import Signal
from django.utils import timezone
from django_tenants import utils as tenant_utils

#: The row of a signed-in session is about to go, for one under a new key or
#: for good, and nothing of it is locked yet: a receiver locks here what comes
#: before a session's row in the order every path keeps
#: (``user.services.logins``). Argument: ``session``.
session_row_changing = Signal()

#: A signed-in session goes on under a new key. Whatever names a session by
#: its key moves it in a receiver of this signal, in the same transaction.
#: Arguments: ``session`` (under the new key) and ``former`` (the key before).
session_key_changed = Signal()

#: How long the new key of a session is noted under the former one: for the
#: requests that had read the session by then and wait for its account, which
#: the database lets them do for half of it (``DB_STATEMENT_TIMEOUT_MS``).
MOVE_NOTED_SECONDS = 60


class SessionStore(CachedDBStore):
    _row_read = False

    def _get_session_from_db(self):
        self._row_read = True
        return super()._get_session_from_db()

    def _drop_entry_without_row(self) -> bool:
        """Whether the session's row is gone; its cache entry goes too."""
        key = self.session_key
        if key is None or DBStore.exists(self, key):
            return False
        self._cache.delete(self.cache_key_prefix + key)
        return True

    def load(self):
        self._row_read = False
        data = super().load()
        if self._row_read and self._drop_entry_without_row():
            self._session_key = None
            return {}
        return data

    def hold_row(self) -> bool:
        """Lock the session's row until the caller's transaction ends and
        read it again: what another request with the same cookie saved in the
        meantime counts, not what this one loaded. False when the row is gone
        (signed out, or under a new key); the loaded data then stays, because
        an emptied session makes the answer delete the browser's cookie,
        which may be the new key by now."""
        if self.modified:
            # What this very request changed (a replaced secret key gives a
            # signed-in session a new hash) is not in the row yet.
            self.save()
        row = (
            self.model.objects.select_for_update()
            .filter(
                session_key=self.session_key, expire_date__gt=timezone.now()
            )
            .first()
        )
        if row is None:
            return False
        self._session_cache = self.decode(row.session_data)
        return True

    @transaction.atomic
    def cycle_key(self):
        """What a signed-in session was given goes on with it
        (``session_key_changed``), and nobody finds the one without the
        other: the new row, which holds the session's data from the start,
        and what names it are committed together.

        A session whose row went while this waited for its account gets none.
        If another request gave it a new key, it goes on under that; if it was
        ended, it is empty from here on."""
        if SESSION_KEY not in self:
            super().cycle_key()
            return
        former = self.session_key
        session_row_changing.send(sender=type(self), session=self)
        if former is not None and not DBStore.exists(self, former):
            self._session_key = self._cache.get(self._move_note(former))
            self._session_cache = (
                {} if self._session_key is None else self.load()
            )
            return
        super().cycle_key()
        session_key_changed.send(sender=type(self), session=self, former=former)
        if former is not None:
            self._cache.set(
                self._move_note(former), self.session_key, MOVE_NOTED_SECONDS
            )

    def _move_note(self, former: str) -> str:
        return f"{self.cache_key_prefix}moved:{former}"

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
        if not must_create:
            self._drop_entry_without_row()

    def delete(self, session_key=None):
        super().delete(session_key)
        key = session_key or self.session_key
        if key is None:
            return
        # The cache keys carry the schema (``tenant.cache``), and the commit
        # can come after the caller has left it.
        schema_name = db.connection.schema_name

        def drop_entry() -> None:
            with tenant_utils.schema_context(schema_name):
                self._cache.delete(self.cache_key_prefix + key)

        transaction.on_commit(drop_entry, robust=True)


def settle(session: SessionBase) -> bool:
    """After Django restored *session*'s person and gave it another key
    (``cycle_key``): save it with the hash that goes with the key. False when
    it had been ended meanwhile: Django still names the person then, and the
    session is a visitor's."""
    if SESSION_KEY not in session:
        session.flush()
        return False
    session.save()
    return True
