"""Single visibility predicate and unread counter for What's New entries.

Every surface (admin page, header badge, summary endpoint) filters through
``visible_entries(request)`` so they never disagree on what a user may see:

- ``withdrawn_at`` is null and ``environment`` matches this deployment;
- ``audience`` is at or below the user's store role
  (``STAFF < ADMIN < OWNER`` via ``tenant.membership.get_membership``);
  ``platform`` entries show ONLY in the control plane (public schema,
  platform superuser);
- ``feature`` is empty, or ``admin.features.store_features(request).shows``
  admits it under ``Kind.SETUP`` — i.e. ``Availability.LIVE``, or
  ``Availability.SETTING_OFF`` when the user holds ``CONFIGURE_PERMISSION``
  (the exact sidebar rule in ``src/admin/features.py``).
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q

from admin.features import Kind as FeatureKind
from admin.features import store_features
from releases.enum import Audience
from releases.environment import active_environment
from releases.managers import WhatsNewEntryQuerySet
from releases.models import WhatsNewEntry
from tenant.enum import TenantMembershipRole
from tenant.features import STORE_FEATURES
from tenant.membership import (
    get_membership,
    is_platform_identity,
    is_platform_superuser,
    resolve_current_tenant,
)

_ROLE_AUDIENCES: dict[str, tuple[str, ...]] = {
    TenantMembershipRole.STAFF: (Audience.STAFF,),
    TenantMembershipRole.ADMIN: (Audience.STAFF, Audience.ADMIN),
    TenantMembershipRole.OWNER: (
        Audience.STAFF,
        Audience.ADMIN,
        Audience.OWNER,
    ),
}

_ALL_STORE_AUDIENCES: tuple[str, ...] = (
    Audience.STAFF,
    Audience.ADMIN,
    Audience.OWNER,
)

_ALL_PLATFORM_AUDIENCES: tuple[str, ...] = (
    Audience.STAFF,
    Audience.ADMIN,
    Audience.OWNER,
    Audience.PLATFORM,
)


def _no_data() -> bool:
    return False


def _allowed_audiences(user: Any, tenant: Any | None) -> tuple[str, ...]:
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return ()

    if tenant is None:
        # Control plane (public schema): platform operators see all audiences,
        # including ``platform`` entries.
        if is_platform_superuser(user):
            return _ALL_PLATFORM_AUDIENCES
        return ()

    # Store host: ``platform`` entries never appear here.
    if is_platform_superuser(user):
        return _ALL_STORE_AUDIENCES

    if not is_platform_identity(user):
        return ()

    membership = get_membership(user, tenant)
    if membership is None:
        return ()
    return _ROLE_AUDIENCES.get(membership.role, ())


def visible_entries(request: Any) -> WhatsNewEntryQuerySet:
    """Entries visible to ``request.user`` in the active schema and deployment."""
    user = getattr(request, "user", None)
    tenant = resolve_current_tenant()
    audiences = _allowed_audiences(user, tenant)
    if not audiences:
        return WhatsNewEntry.objects.none()

    qs = (
        WhatsNewEntry.objects.for_list()
        .live()
        .filter(
            environment=active_environment(),
            audience__in=audiences,
        )
    )

    if tenant is not None:
        features = store_features(request)
        visible_features = [
            name
            for name in STORE_FEATURES
            if features.shows(
                request,
                name,
                kind=FeatureKind.SETUP,
                has_data=_no_data,
            )
        ]
        qs = qs.filter(Q(feature="") | Q(feature__in=visible_features))

    return qs


def unread_count(request: Any) -> int:
    """Number of visible entries published after ``request.user.whats_new_seen_at``."""
    user = getattr(request, "user", None)
    seen_at = getattr(user, "whats_new_seen_at", None)
    if seen_at is None:
        return 0
    return visible_entries(request).filter(published_at__gt=seen_at).count()
