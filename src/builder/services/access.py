"""Who may write the page builder's data.

The four permissions the editor's routes check, what an AI app is refused
whatever its person's role, and the one place a request is refused
(``require_permission``): every write in ``builder.services`` starts here.
"""

from __future__ import annotations

from typing import Any

from django.core.exceptions import PermissionDenied

from builder.errors import AgentCannotPublish
from tenant.auth_backends import TenantRolePermissionBackend
from tenant.staff_actors import agent_client

VIEW_PERMISSION = "builder.view_builderdocument"
CHANGE_PERMISSION = "builder.change_builderdocument"
PUBLISH_PERMISSION = "builder.add_builderrelease"
DELETE_PERMISSION = "builder.delete_builderdocument"

#: What an AI app is refused whatever its person's role: each of these
#: changes what visitors see (deleting a released page is a release too).
AGENT_REFUSED_PERMISSIONS = frozenset({PUBLISH_PERMISSION, DELETE_PERMISSION})


def require_person(user: Any) -> None:
    """Refuse an AI app what only a person may do (``agent_cannot_publish``).

    An AI app edits drafts and nothing more: a release, a schedule, a
    rollback or a page deletion puts its work in front of visitors, and
    that stays a person's decision.
    """
    if agent_client(user) is not None:
        raise AgentCannotPublish()


def require_permission(user: Any, permission: str) -> None:
    """*user* may do what *permission* names, or the request is refused.

    An AI app's token is refused every permission in
    ``AGENT_REFUSED_PERMISSIONS``, and the rest is decided by its person's
    store role alone: ``has_perm``'s superuser short-circuit would hand a
    platform superuser's AI app every permission (``agent.staff``).
    """
    if agent_client(user) is not None:
        if permission in AGENT_REFUSED_PERMISSIONS:
            require_person(user)
        if not TenantRolePermissionBackend().has_perm(user, permission):
            raise PermissionDenied
        return
    if not user.has_perm(permission):
        raise PermissionDenied


def staff_summary(actor: Any) -> dict[str, Any] | None:
    """``{id, name}`` of a staff member for a response, or ``None``."""
    if actor is None:
        return None
    name = (
        actor.get_full_name().strip() if hasattr(actor, "get_full_name") else ""
    )
    return {"id": actor.pk, "name": name or actor.get_username()}
