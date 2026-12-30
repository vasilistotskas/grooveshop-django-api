"""How a staff member gets from the store admin into the storefront editor.

The editor runs on the store's own host, where no one is signed in as staff:
staff identities live in the public schema, a storefront visitor's session is
a customer's. So the admin hands over a **ticket** and the storefront trades
it for a short-lived **staff token**:

1. In the store admin ("Edit storefront"), ``mint_ticket`` stores the staff
   member's id, their session and its hash (``tickets.StaffSignIn``) under a
   random key in Redis for ``BUILDER_STAFF_TICKET_TTL_SECONDS`` and the browser is sent to ``https://<store>/_builder?ticket=``.
2. The storefront's SERVER posts the ticket to ``POST builder/staff-session``.
   ``open_session`` consumes it atomically (``GETDEL``: two requests with the
   same ticket cannot both win), checks that the sign-in it came from still
   stands and that the person still may edit this store's pages, and mints a ``PlatformStaffToken`` of scope ``builder``.
3. The token is the storefront's to keep in its own HttpOnly cookie; it names
   no more than the builder's routes, is not renewed by use and ends at its
   expiry (``BUILDER_STAFF_SESSION_TTL_SECONDS``), or when the person signs
   out of the admin it was opened from (``end_sessions_opened_from``): that
   session notes the token's digest.

This is the single-use ticket of the WebSocket applied to staff
(``core.tickets`` mints and spends both). The cache key is per store (the
cache key function adds the schema), so a ticket minted on one store finds
nothing on another.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpRequest
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext_lazy as _
from django_tenants.utils import get_public_schema_name, schema_context

from admin import staff_mfa
from builder.errors import BuilderError
from builder.services.access import VIEW_PERMISSION
from core import tickets
from core.session_store import SessionStore
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tenant.enum import StaffTokenScope, TenantMembershipRole
from tenant.membership import get_current_tenant, get_membership
from tenant.models import PlatformStaffToken
from tenant.staff_actors import resolve_staff, staff_id

#: The admin session's note of the builder tokens opened from it, by digest.
_OPENED = "builder_sessions"

#: ``role`` in the session answer for a platform superuser, who holds no
#: membership.
SUPERUSER_ROLE = "superuser"

#: Every ``role`` the session answer can carry.
ROLES = (*TenantMembershipRole.values, SUPERUSER_ROLE)


class InvalidTicket(BuilderError):
    default_code = "invalid_ticket"
    default_detail = _("The ticket is not valid.")


def mint_ticket(request: HttpRequest) -> str:
    """A single-use ticket for the staff identity signed in to the admin of
    the store being served, valid for ``BUILDER_STAFF_TICKET_TTL_SECONDS``."""
    user: Any = request.user
    session_key = request.session.session_key
    identity = staff_id(user)
    if identity is None:
        raise PermissionDenied
    assert session_key is not None  # a signed-in session is stored
    return tickets.mint(
        tickets.BUILDER_EDITOR,
        tickets.StaffSignIn(
            identity, user.get_session_auth_hash(), session_key
        ),
        settings.BUILDER_STAFF_TICKET_TTL_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class Staff:
    """The person behind a builder session, as the editor needs them."""

    staff_id: int
    name: str
    role: str


@dataclass(frozen=True, slots=True)
class Session:
    token: str
    expires_at: datetime
    staff: Staff


def describe(user: Any) -> Staff | None:
    """*user* as a builder session states them in the store being served,
    or ``None`` when they hold no role here.

    ``user`` carries the provenance stamp, so its permissions resolve
    through the role backend like the admin's.
    """
    if user.is_superuser:
        role = SUPERUSER_ROLE
    else:
        membership = get_membership(user, get_current_tenant())
        if membership is None:
            return None
        role = membership.role
    return Staff(
        staff_id=user.pk,
        name=user.get_full_name().strip() or user.get_username(),
        role=role,
    )


def open_session(ticket: str) -> Session:
    """Trade a ticket for a builder session token.

    Everything is checked when the ticket is spent, not when it was
    minted: the person must still be an active staff member who may see
    this store's pages (the role backend, through the provenance stamp), and
    their password and authenticator app the ones of the sign-in that minted
    it, still signed in. The account and the admin session are held from that
    check until the token is written, so a change or a sign-out comes before
    both or ends the token with the others.
    Any failure is the same ``invalid_ticket``, so a probe learns nothing.
    """
    sign_in = tickets.spend(tickets.BUILDER_EDITOR, ticket) if ticket else None
    if sign_in is None:
        raise InvalidTicket()
    with transaction.atomic():
        user = resolve_staff([sign_in.staff_id]).get(sign_in.staff_id)
        if (
            user is None
            or not (user.is_active and user.is_staff)
            or not staff_mfa.hold_account(user)
            or not constant_time_compare(
                sign_in.auth_hash, user.get_session_auth_hash()
            )
        ):
            raise InvalidTicket()
        admin_session = SessionStore(sign_in.session_key)
        if not admin_session.hold_row():
            raise InvalidTicket()
        setattr(user, PLATFORM_IDENTITY_ATTR, True)
        # The role backend grants the view permission to a member only, so
        # a person who passes it has a role here.
        staff = describe(user) if user.has_perm(VIEW_PERMISSION) else None
        if staff is None:
            raise InvalidTicket()

        with schema_context(get_public_schema_name()):
            instance, token = PlatformStaffToken.objects.create(
                user,
                expiry=timedelta(
                    seconds=settings.BUILDER_STAFF_SESSION_TTL_SECONDS
                ),
                scope=StaffTokenScope.BUILDER,
            )
        admin_session[_OPENED] = [
            *admin_session.get(_OPENED, ()),
            instance.digest,
        ]
        admin_session.save()
    expires_at = instance.expiry
    assert expires_at is not None  # a session always has an expiry
    return Session(token=token, expires_at=expires_at, staff=staff)


def end_sessions_opened_from(session_key: str) -> None:
    """End the builder sessions opened from the admin session under
    *session_key*, which is signing out, and that session with them: a ticket
    of it, spent from now on, finds none."""
    with transaction.atomic():
        admin_session = SessionStore(session_key)
        if not admin_session.hold_row():
            return
        opened = admin_session.get(_OPENED, [])
        with schema_context(get_public_schema_name()):
            PlatformStaffToken.objects.filter(digest__in=opened).delete()
        admin_session.delete()
