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
from django.apps import apps
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.backends.cached_db import (
    SessionStore as CachedDBStore,
)
from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.db import transaction
from django.utils import timezone
from django_tenants import utils as tenant_utils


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
            # A key this very request made (a rotated secret) has an empty
            # row until it is saved.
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

    def cycle_key(self):
        """A signed-in session under a new key (Django gives one when the
        secret key was replaced) keeps its API token."""
        former = self.session_key
        super().cycle_key()
        if SESSION_KEY in self:
            apps.get_model("user", "LoginToken").objects.filter(
                session_key=former
            ).update(session_key=self.session_key)

    def save(self, must_create=False):
        super().save(must_create)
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
