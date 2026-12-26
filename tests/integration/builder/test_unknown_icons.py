"""An icon that does not exist is refused when a save brings it in, and stops
nothing on a page that holds it already."""

from __future__ import annotations

import contextlib
import copy
from datetime import timedelta
from io import StringIO
from typing import Any
from unittest import mock

import pytest
from allauth.idp.oidc.models import Client
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from agent.staff import STAFF_CLIENT_SCOPES
from builder import block_upgrades, preview_links, scheduling
from builder.errors import DocumentInvalid
from builder.icons import ICON_FORMAT
from builder.models import BuilderDocument, BuilderVersion, DocumentKind
from builder.services import drafts, publishing, review
from builder.storefront import clear_catalogue_cache
from tenant.models import TenantDomain
from tests.integration.builder.agent_writes.support import DOMAIN, HOME, bearer
from tests.integration.builder.conftest import api_as
from tests.utils.builder import (
    TEXT,
    _schema,
    default_blocks,
    document,
    reviewed_now,
    section,
)
from tests.utils.store_settings import switch_store_settings

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("features_on", "icon_catalogue"),
]

GONE = "i-lucide-gone"
ICON = "/sections/a/settings/icon"


def _badge_block(version: int = 1) -> dict[str, Any]:
    return {
        "type": "badge",
        "version": version,
        "accepts": [],
        "schema": _schema(
            icon={
                "type": "string",
                "maxLength": 64,
                "pattern": "^i-lucide-[a-z0-9]+(?:-[a-z0-9]+)*$",
                "format": ICON_FORMAT,
            },
            label=TEXT,
        ),
        "translatable": ["/label"],
        "refs": {},
        "linkRefs": [],
        "limits": {},
        "children": {"allowed": []},
        "kinds": ["section"],
    }


@pytest.fixture
def icon_catalogue(catalogue):
    catalogue.blocks = [*default_blocks(), _badge_block()]
    catalogue.icon_sets = {"lucide": ["shield", "shield-check", "zap"]}
    clear_catalogue_cache()
    return catalogue


def _page(icon: str = GONE, label: str = "Old", version: int = 1) -> Any:
    return document(
        ("a", section(f"badge@{version}", {"icon": icon, "label": label}))
    )


@pytest.fixture
def page(admin) -> BuilderDocument:
    """A page whose stored draft names an icon the set does not have."""
    return BuilderDocument.objects.create(
        key=HOME,
        kind=DocumentKind.TEMPLATE,
        draft=_page(),
        draft_i18n={},
        draft_revision=1,
        updated_by_staff=admin,
    )


def _app(tenant, person):
    """An AI app's client for *person*."""
    TenantDomain.objects.create(tenant=tenant, domain=DOMAIN, is_primary=True)
    switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)
    app = Client.objects.create(name="Claude")
    app.set_scopes(list(STAFF_CLIENT_SCOPES))
    app.save()
    return bearer(app, person)


def _put(client, draft: Any, revision: int):
    return client.put(
        reverse("builder:document-draft", kwargs={"key": HOME}),
        {"draft": draft, "i18n": {}},
        format="json",
        headers={"If-Match": str(revision), "Accept-Language": "en"},
    )


def _release(version: BuilderVersion) -> None:
    publishing.create_release(None, {HOME: version.pk}, note="")


REFUSED = {
    "path": ICON,
    "code": "unknown_icon",
    "message": (
        'There is no icon called "i-lucide-shield-tick". Close names: '
        "i-lucide-shield, i-lucide-shield-check."
    ),
    "document": None,
    "params": {"icon": "i-lucide-shield-tick"},
}


class TestANewName:
    @pytest.mark.parametrize("app", [False, True])
    def test_is_refused_with_the_near_ones(self, tenant, admin, page, app):
        client = _app(tenant, admin) if app else api_as(admin)

        answer = _put(client, _page("i-lucide-shield-tick"), 1)

        assert answer.status_code == status.HTTP_400_BAD_REQUEST
        assert answer.json()["code"] == "invalid_document"
        assert answer.json()["errors"] == [REFUSED]
        page.refresh_from_db()
        assert page.draft == _page()

    def test_is_refused_on_a_new_document(self, admin):
        with pytest.raises(DocumentInvalid) as refusal:
            drafts.save_draft(
                admin, key=HOME, draft=_page(), i18n={}, expected_revision=0
            )

        assert [(i.path, i.code) for i in refusal.value.issues] == [
            (ICON, "unknown_icon")
        ]
        assert not BuilderDocument.objects.exists()

    def test_is_refused_in_a_live_preview(self, admin, page):
        copies = {HOME: (_page("i-lucide-no-such"), {})}

        with pytest.raises(DocumentInvalid) as refusal:
            review.preview(admin, page_key="home", locale="el", copies=copies)

        assert [(i.document, i.path, i.code) for i in refusal.value.issues] == [
            (HOME, ICON, "unknown_icon")
        ]


class TestANameThePageHolds:
    @pytest.mark.parametrize("app", [False, True])
    def test_is_saved_with_another_change(self, tenant, admin, page, app):
        client = _app(tenant, admin) if app else api_as(admin)

        answer = _put(client, _page(label="New"), 1)

        assert answer.status_code == status.HTTP_200_OK
        page.refresh_from_db()
        assert page.draft == _page(label="New")

    def test_is_previewed_shared_and_named(self, admin, page):
        copies = {HOME: (_page(label="New"), {})}

        assert review.preview(
            admin, page_key="home", locale="el", copies=copies
        )
        link, _token = preview_links.create(
            admin, keys=[HOME], reviewed=reviewed_now(HOME)
        )
        version = drafts.create_checkpoint(admin, key=HOME)

        assert link.snapshots[HOME]["data"] == _page()
        assert version.data == _page()

    def test_is_published_and_scheduled(self, admin, page):
        assert publishing.check_publish(admin, keys=[HOME]).ok
        scheduling.schedule_publish(
            admin,
            keys=[HOME],
            reviewed=reviewed_now(HOME),
            when=timezone.now() + timedelta(hours=1),
        )
        result = publishing.publish(
            admin, keys=[HOME], reviewed=reviewed_now(HOME)
        )

        assert result.changed == (HOME,)

    def test_comes_back_with_an_old_version_and_is_saved_after(
        self, admin, page
    ):
        drafts.create_checkpoint(admin, key=HOME)
        drafts.save_draft(
            admin,
            key=HOME,
            draft=_page("i-lucide-zap"),
            i18n={},
            expected_revision=1,
        )

        drafts.restore_version(admin, key=HOME, number=1, expected_revision=2)
        saved = drafts.save_draft(
            admin,
            key=HOME,
            draft=_page(label="New"),
            i18n={},
            expected_revision=3,
        )

        assert saved.draft == _page(label="New")

    def test_does_not_stop_an_upgrade_of_its_block(
        self, admin, page, icon_catalogue, tenant, monkeypatch
    ):
        version = drafts.create_checkpoint(admin, key=HOME)
        _release(version)
        icon_catalogue.blocks = [*default_blocks(), _badge_block(2)]
        icon_catalogue.hash = "badge-2"
        clear_catalogue_cache()
        monkeypatch.setitem(
            block_upgrades.UPGRADES, "badge", {1: copy.deepcopy}
        )

        with mock.patch(
            "core.management.tenant_mixin.tenant_utils.tenant_context",
            lambda _tenant: contextlib.nullcontext(),
        ):
            call_command(
                "persist_block_upgrades",
                "--tenant",
                tenant.schema_name,
                stdout=StringIO(),
            )

        page.refresh_from_db()
        version.refresh_from_db()
        assert page.draft == _page(version=2)
        assert version.data == _page(version=2)
