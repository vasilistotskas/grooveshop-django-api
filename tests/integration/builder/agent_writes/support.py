"""A store, an app token and the calls the AI app tests make."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

from allauth.idp.oidc.models import Client, Token
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from agent.staff import STAFF_SCOPE_PERMISSIONS
from builder import staff_session
from builder.models import (
    BuilderDocument,
    BuilderVersion,
)
from builder.services import drafts
from tests.integration.builder.conftest import api_as
from tests.utils.builder import document, hero

HOME = "template:home"


PAGE = "page:our-story"


DOMAIN = "builder-agent.example"


RESOURCE = f"https://{DOMAIN}/mcp/admin"


EVERY_SCOPE = list(STAFF_SCOPE_PERMISSIONS)


BUILDER_READ = "admin:builder:read"


BUILDER_WRITE = "admin:builder:write"


NO_BUILDER = [
    scope for scope in EVERY_SCOPE if scope not in {BUILDER_READ, BUILDER_WRITE}
]


READ_ONLY = [scope for scope in EVERY_SCOPE if scope != BUILDER_WRITE]


def bearer(
    app: Client,
    user,
    scopes: list[str] = EVERY_SCOPE,
    *,
    resource: str = RESOURCE,
) -> APIClient:
    """An API client holding an access token *app* was issued for *user*."""
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN,
        client=app,
        user=user,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(raw)
    token.set_scopes(scopes)
    token.set_resources([resource])
    token.save()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return client


def save(user, title: str, revision: int, key: str = HOME) -> None:
    drafts.save_draft(
        user,
        key=key,
        draft=document(("a", hero(title))),
        i18n={},
        expected_revision=revision,
    )


def put(
    client: APIClient, title: str, revision: int, *, assistant: bool = False
):
    return client.put(
        reverse("builder:document-draft", kwargs={"key": HOME}),
        {
            "draft": document(("a", hero(title))),
            "i18n": {},
            "assistant": assistant,
        },
        format="json",
        headers={"If-Match": str(revision)},
    )


def editor_session(person) -> APIClient:
    """The editor's own session, opened the way the storefront opens it."""
    token = (
        APIClient()
        .post(
            reverse("builder:staff-session"),
            {"ticket": staff_session.mint_ticket(person)},
            format="json",
        )
        .json()["token"]
    )
    editor = APIClient()
    editor.credentials(HTTP_AUTHORIZATION=f"StaffBearer {token}")
    return editor


def history(person) -> list[dict[str, Any]]:
    return (
        api_as(person)
        .get(reverse("builder:version-list", kwargs={"key": HOME}))
        .json()["results"]
    )


def title_of(number: int) -> str:
    version = BuilderVersion.objects.get(document__key=HOME, number=number)
    return version.data["sections"]["a"]["settings"]["title"]


def draft_title() -> str:
    draft = BuilderDocument.objects.get(key=HOME).draft
    return draft["sections"]["a"]["settings"]["title"]
