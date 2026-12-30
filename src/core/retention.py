"""One batched delete for every retention sweep.

A sweep that deletes years of backlog in one statement holds a long lock
and loads every row into the deletion collector; deleting by primary-key
batch bounds both. The batch size is ``settings.RETENTION_PURGE_BATCH_SIZE``.
"""

from __future__ import annotations

from itertools import batched

from allauth.idp.oidc.models import Token
from allauth.usersessions.models import UserSession
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone
from knox.models import get_token_model

from core.api.tokens import session_login


def delete_in_batches(stale: QuerySet) -> int:
    """Delete every row of ``stale``, one batch of primary keys at a time.

    Goes through the ORM, never a raw statement, so cascades and the
    signals that remove a row's files still run. Returns the number of
    ``stale``'s own model rows deleted, not the cascaded ones.

    Each batch is read under row locks (``FOR UPDATE`` of ``stale``'s own
    table, waiting for a writer that holds one) and deleted in the same
    transaction: a row another writer made no longer stale before the
    read (a knox token renewed, an outbox event sent again) is not read,
    and none read can change until the delete commits.
    """
    model = stale.model
    batch_size = settings.RETENTION_PURGE_BATCH_SIZE
    deleted = 0
    while True:
        with transaction.atomic():
            pks = list(
                stale.select_for_update(of=("self",)).values_list(
                    "pk", flat=True
                )[:batch_size]
            )
            if not pks:
                return deleted
            _, per_model = model._base_manager.filter(pk__in=pks).delete()
        deleted += per_model.get(model._meta.label, 0)


def purge_orphaned_user_sessions() -> int:
    """Delete allauth ``UserSession`` rows whose Django session is gone.

    allauth purges a user's dead rows only when that same user logs in
    again or opens the sessions page (``UserSessionManager.purge_and_list``),
    so a customer who never returns keeps an IP and a user agent forever.
    Run it right after ``clearsessions``: the session row is the source of
    truth, so a row without one is, by allauth's own rule, dead. Needs no
    age setting.
    """
    return delete_in_batches(
        UserSession.objects.exclude(
            session_key__in=Session.objects.values("session_key")
        )
    )


def _has_customer_tokens() -> bool:
    """Knox lives in the store schemas only: not in ``public``."""
    table = get_token_model()._meta.db_table
    return table in connection.introspection.table_names()


def purge_tokens_of_expired_sessions() -> int:
    """Delete the API token each expired session was given, in the active
    schema: the login has ended, and the storefront signs the customer out by
    the session.

    Run it before ``clearsessions``, which deletes the rows that name them. A
    session that names none leaves its token to its own expiry: which one it
    was is not known, and another session of the customer may use it.
    """
    if not _has_customer_tokens():
        return 0
    batch_size = settings.RETENTION_PURGE_BATCH_SIZE
    expired = Session.objects.filter(expire_date__lt=timezone.now())
    given = (
        login
        for session in expired.iterator(chunk_size=batch_size)
        if (login := session_login(session.get_decoded())) is not None
    )
    tokens = get_token_model().objects
    return sum(
        delete_in_batches(tokens.filter(digest__in=logins))
        for logins in batched(given, batch_size)
    )


def purge_expired_auth_tokens() -> int:
    """Delete knox and OAuth tokens past their expiry, in the active schema.

    knox deletes a user's expired tokens only when that user authenticates
    again, and ships no sweep. allauth's IdP never deletes its own: an
    access or refresh token, and since 65.22 an authorization code, stays
    a row of ``allauth_idp_oidc.Token`` (its ``oidc_cleartokens`` command
    is this rule in one statement). A token's own expiry is the rule, so
    there is no setting.
    """
    deleted = delete_in_batches(Token.objects.all().expired())
    if _has_customer_tokens():
        deleted += delete_in_batches(
            get_token_model().objects.filter(expiry__lt=timezone.now())
        )
    return deleted
