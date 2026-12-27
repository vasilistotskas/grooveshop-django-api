"""A stored block whose store feature is off never blocks saving or publishing.

Every new store starts with ``offers_preview`` (feature ``promotions``) and
``loyalty_hero`` (feature ``loyalty``) on ``template:home``, while both
features are off by default. Keeping a stored node (same id, same block type
name) is allowed on draft saves, AI-app writes, checkpoints, restores and
publishes; introducing a new feature-off node or changing a kept node's type
to one is still refused with ``feature_disabled``.

This module deliberately runs WITHOUT the ``features_on`` fixture: features
are resolved through the real ``tenant.features.feature_on`` path.
"""

from __future__ import annotations

import copy
import secrets
from datetime import timedelta
from unittest.mock import patch

import pytest
from allauth.idp.oidc.models import Client, Token
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from agent.staff import STAFF_CLIENT_SCOPES, STAFF_SCOPE_PERMISSIONS
from builder.errors import DocumentInvalid
from builder.models import BuilderDocument, BuilderVersion, DocumentKind
from builder.services import drafts, publishing
from builder.stored import Kept
from builder.storefront import clear_catalogue_cache
from tenant.features import feature_on
from tenant.models import TenantDomain
from tests.utils.builder import (
    TEXT,
    _schema,
    default_blocks,
    document,
    hero,
    reviewed_now,
    section,
)
from tests.utils.store_settings import switch_store_settings

pytestmark = [pytest.mark.django_db]

HOME = "template:home"
DOMAIN = "builder-features.example"
RESOURCE = f"https://{DOMAIN}/mcp/admin"


@pytest.fixture
def home_catalogue(catalogue):
    """The test catalogue plus ``offers_preview``, ``loyalty_hero`` and
    ``faq`` so ``template:home`` exercises the real feature-off blocks."""
    catalogue.blocks = [
        *default_blocks(),
        {
            "type": "offers_preview",
            "version": 1,
            "accepts": [],
            "schema": _schema(),
            "translatable": [],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
            "feature": "promotions",
        },
        {
            "type": "loyalty_hero",
            "version": 1,
            "accepts": [],
            "schema": _schema(),
            "translatable": [],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
            "feature": "loyalty",
        },
        {
            "type": "faq",
            "version": 1,
            "accepts": [],
            "schema": _schema(heading=TEXT),
            "translatable": ["/heading"],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
        },
    ]
    clear_catalogue_cache()
    return catalogue


@pytest.fixture
def features_off(tenant):
    """Both ``promotions`` and ``loyalty`` are off on this store, and
    ``staff_ai_access`` is on so an AI app can call the staff builder API."""
    TenantDomain.objects.create(tenant=tenant, domain=DOMAIN, is_primary=True)
    switch_store_settings(
        PROMOTIONS_ENABLED=False,
        LOYALTY_ENABLED=False,
        STAFF_AI_ACCESS_ENABLED=True,
    )
    assert feature_on("promotions") is False
    assert feature_on("loyalty") is False


@pytest.fixture
def home_doc(home_catalogue, features_off, admin) -> BuilderDocument:
    """A seeded-style ``template:home`` draft holding ``offers_preview`` and
    ``loyalty_hero`` while both features are off."""
    return BuilderDocument.objects.create(
        key=HOME,
        kind=DocumentKind.TEMPLATE,
        draft=document(
            ("hero_1", hero("Welcome")),
            ("offers_1", section("offers_preview@1")),
            ("loyalty_1", section("loyalty_hero@1")),
        ),
        draft_i18n={},
        draft_revision=1,
        updated_by_staff=admin,
    )


def _agent_client(user) -> APIClient:
    app = Client.objects.create(name="Claude")
    app.set_scopes(list(STAFF_CLIENT_SCOPES))
    app.save()
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN,
        client=app,
        user=user,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(raw)
    token.set_scopes(list(STAFF_SCOPE_PERMISSIONS))
    token.set_resources([RESOURCE])
    token.save()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return client


def _put_draft(client: APIClient, draft: dict, revision: int):
    return client.put(
        reverse("builder:document-draft", kwargs={"key": HOME}),
        {"draft": draft, "i18n": {}},
        format="json",
        headers={"If-Match": str(revision)},
    )


def test_ai_app_can_add_section_and_remove_feature_off_block_and_keeps_prior_version(
    admin, home_doc
):
    client = _agent_client(admin)

    # 1. Add an FAQ section while keeping both feature-off sections.
    with_faq = copy.deepcopy(home_doc.draft)
    with_faq["sections"]["faq_1"] = section("faq@1", {"heading": "Questions"})
    with_faq["order"].append("faq_1")

    added = _put_draft(client, with_faq, revision=1)
    assert added.status_code == status.HTTP_200_OK
    assert added.json()["draftRevision"] == 2

    # _keep_before_ai froze the person's prior draft as version 1 before
    # recording the AI app's checkpoint as version 2.
    versions = list(
        BuilderVersion.objects.filter(document=home_doc).order_by("number")
    )
    assert [(v.number, v.agent) for v in versions] == [
        (1, ""),
        (2, "Claude"),
    ]
    assert set(versions[0].data["sections"]) == {
        "hero_1",
        "offers_1",
        "loyalty_1",
    }
    assert set(versions[1].data["sections"]) == {
        "hero_1",
        "offers_1",
        "loyalty_1",
        "faq_1",
    }

    # 2. Remove offers_preview while loyalty_hero stays.
    without_offers = copy.deepcopy(with_faq)
    del without_offers["sections"]["offers_1"]
    without_offers["order"].remove("offers_1")

    removed = _put_draft(client, without_offers, revision=2)
    assert removed.status_code == status.HTTP_200_OK
    assert removed.json()["draftRevision"] == 3
    home_doc.refresh_from_db()
    assert list(home_doc.draft["order"]) == ["hero_1", "loyalty_1", "faq_1"]


def test_person_can_edit_unrelated_section_text_on_home(admin, home_doc):
    updated = copy.deepcopy(home_doc.draft)
    updated["sections"]["hero_1"]["settings"]["title"] = "Summer sale"

    saved = drafts.save_draft(
        admin,
        key=HOME,
        draft=updated,
        i18n={},
        expected_revision=1,
    )

    assert saved.draft_revision == 2
    assert saved.draft["sections"]["hero_1"]["settings"]["title"] == (
        "Summer sale"
    )
    assert "offers_1" in saved.draft["sections"]
    assert "loyalty_1" in saved.draft["sections"]


def test_publishing_home_with_kept_feature_off_blocks_succeeds(admin, home_doc):
    result = publishing.publish(
        admin,
        keys=[HOME],
        reviewed=reviewed_now(HOME),
        note="Initial publish",
    )

    assert result.changed == (HOME,)
    assert HOME in result.release.versions


def test_introducing_a_new_feature_off_node_is_refused(admin, home_doc):
    with_new = copy.deepcopy(home_doc.draft)
    with_new["sections"]["loyalty_2"] = section("loyalty_hero@1")
    with_new["order"].append("loyalty_2")

    with pytest.raises(DocumentInvalid) as exc:
        drafts.save_draft(
            admin,
            key=HOME,
            draft=with_new,
            i18n={},
            expected_revision=1,
        )

    assert [(i.path, i.code) for i in exc.value.issues] == [
        ("/sections/loyalty_2/type", "feature_disabled")
    ]


def test_changing_a_kept_nodes_type_to_a_feature_off_block_is_refused(
    admin, home_doc
):
    replaced = copy.deepcopy(home_doc.draft)
    replaced["sections"]["hero_1"] = section("loyalty_hero@1")

    with pytest.raises(DocumentInvalid) as exc:
        drafts.save_draft(
            admin,
            key=HOME,
            draft=replaced,
            i18n={},
            expected_revision=1,
        )

    assert [(i.path, i.code) for i in exc.value.issues] == [
        ("/sections/hero_1/type", "feature_disabled")
    ]


def test_a_person_restoring_a_version_holding_a_feature_off_block_succeeds(
    admin, home_doc
):
    """A person's restore never validates, so this proves the checkpoint and
    the restored draft keep the blocks, not the validation."""
    checkpoint = drafts.create_checkpoint(admin, key=HOME, note="With loyalty")
    assert checkpoint.number == 1

    # Remove the feature-off blocks from the draft.
    drafts.save_draft(
        admin,
        key=HOME,
        draft=document(("hero_1", hero("Clean"))),
        i18n={},
        expected_revision=1,
    )

    restored = drafts.restore_version(
        admin, key=HOME, number=1, expected_revision=2
    )

    assert restored.draft_revision == 3
    assert set(restored.draft["sections"]) == {
        "hero_1",
        "offers_1",
        "loyalty_1",
    }


def _restore(client: APIClient, number: int, revision: int):
    return client.post(
        reverse(
            "builder:version-restore", kwargs={"key": HOME, "number": number}
        ),
        headers={"If-Match": str(revision)},
    )


def test_an_ai_app_restoring_over_a_draft_holding_feature_off_blocks_succeeds(
    admin, home_doc
):
    """An AI app's restore first freezes the draft it replaces
    (``_keep_before_ai``), and that draft is checked against the catalogue
    with its own nodes kept: it holds the feature-off blocks."""
    drafts.create_checkpoint(admin, key=HOME, note="Before")
    # The person edits an unrelated section, so the newest version no longer
    # holds the draft and the freeze has something to record.
    edited = copy.deepcopy(home_doc.draft)
    edited["sections"]["hero_1"]["settings"]["title"] = "Summer sale"
    drafts.save_draft(
        admin, key=HOME, draft=edited, i18n={}, expected_revision=1
    )

    restored = _restore(_agent_client(admin), number=1, revision=2)

    assert restored.status_code == status.HTTP_200_OK
    home_doc.refresh_from_db()
    assert set(home_doc.draft["sections"]) == {
        "hero_1",
        "offers_1",
        "loyalty_1",
    }
    # The person's edited draft was frozen before the restore replaced it.
    frozen = BuilderVersion.objects.get(document=home_doc, number=2)
    assert frozen.agent == ""
    assert frozen.data["sections"]["hero_1"]["settings"]["title"] == (
        "Summer sale"
    )
    assert set(frozen.data["sections"]) == {
        "hero_1",
        "offers_1",
        "loyalty_1",
    }


def test_the_ai_restore_fails_when_the_kept_nodes_are_not_passed(
    admin, home_doc
):
    """The control: without ``kept`` the frozen draft holds feature-off
    blocks the validator refuses, so the restore itself fails."""
    drafts.create_checkpoint(admin, key=HOME, note="Before")
    edited = copy.deepcopy(home_doc.draft)
    edited["sections"]["hero_1"]["settings"]["title"] = "Summer sale"
    drafts.save_draft(
        admin, key=HOME, draft=edited, i18n={}, expected_revision=1
    )

    with patch("builder.services.drafts.kept_of", return_value=Kept()):
        restored = _restore(_agent_client(admin), number=1, revision=2)

    assert restored.status_code == status.HTTP_400_BAD_REQUEST
    assert "feature_disabled" in restored.content.decode()
