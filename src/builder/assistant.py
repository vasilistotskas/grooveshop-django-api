"""What the editor's AI assistant can do in this store, as this person sees it.

The assistant runs in the agent gateway with the store's AI profile
(``tenant.ai_providers``) and is held to the store's monthly AI budget
(``tenant.ai_usage``). The editor shows its panel from this answer instead of
guessing: whether the store has an AI profile, the store admin page where this
person sets it up (only for someone who may change the store's own row, as
``builder.features`` answers a feature's page), and the month's budget with
the moment it renews. The gateway checks the profile and the budget again on
every ask; this answer only decides what the panel says first.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, TypedDict

from django.urls import reverse
from django.utils.translation import gettext as _

from builder.errors import NotFoundError
from core.utils.tenant_urls import get_tenant_api_base_url
from tenant.ai_providers import serialize_ai_profile
from tenant.ai_usage import budget
from tenant.membership import bound_tenant

#: Changing the store's own ``Tenant`` row, where its AI profile lives: the
#: narrow grant ADMIN and OWNER hold (``tenant.auth_backends``).
CHANGE_AI_PROFILE_PERMISSION = "tenant.change_tenant"


class AssistantBudget(TypedDict):
    exhausted: bool
    resets_at: datetime


class AssistantState(TypedDict):
    available: bool
    settings_url: str | None
    budget: AssistantBudget


def assistant_state(user: Any) -> AssistantState:
    """The assistant in the store being served, as *user* sees it."""
    tenant = bound_tenant()
    if tenant is None:
        # Builder routes serve a store; the platform host has no assistant.
        raise NotFoundError(_("There is no store here."))
    month = budget(tenant)
    settings_url = None
    if user.has_perm(CHANGE_AI_PROFILE_PERMISSION):
        settings_url = get_tenant_api_base_url() + reverse(
            "admin:tenant_tenant_change", args=[tenant.pk]
        )
    return {
        "available": serialize_ai_profile(tenant) is not None,
        "settings_url": settings_url,
        "budget": {
            "exhausted": month.exhausted,
            "resets_at": month.resets_at,
        },
    }
