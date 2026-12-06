"""Integration tests for ``builder.BrandGuide``, its service, API and admin."""

from __future__ import annotations

import secrets
from datetime import timedelta

import pytest
from allauth.idp.oidc.models import Client, Token
from django.db import IntegrityError
from django.db.models.query import QuerySet
from django.test import Client as DjangoClient
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from agent.staff import STAFF_CLIENT_SCOPES
from builder import brand_guide
from builder.models import BrandGuide, FormOfAddress
from builder.views import brand_guide as brand_guide_views
from builder.views.brand_guide import RestoreGuidePermissions
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import TenantDomain
from tests.integration.builder.conftest import api_as
from tests.utils.staff import store_staff
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

DOMAIN = "brand-guide.example"
RESOURCE = f"https://{DOMAIN}/mcp/admin"
BUILDER_READ = "admin:builder:read"
BUILDER_WRITE = "admin:builder:write"


def _payload(
    *,
    form_of_address: str = "formal",
    never_translate: list[str] | None = None,
    el_tone: str = "Φιλικό και επαγγελματικό.",
    en_tone: str | None = "Friendly and professional.",
    el_about: str = "Ηλεκτρονικό κατάστημα.",
    en_about: str = "Online store.",
) -> dict:
    languages: dict = {
        "el": {
            "about": el_about,
            "tone": el_tone,
            "avoid": "Υπερβολές.",
            "examples": ["Καλώς ήρθατε."],
        }
    }
    if en_tone is not None:
        languages["en"] = {
            "about": en_about,
            "tone": en_tone,
            "avoid": "Hype.",
            "examples": ["Welcome."],
        }
    return {
        "formOfAddress": form_of_address,
        "neverTranslate": (
            ["GrooveShop"] if never_translate is None else never_translate
        ),
        "languages": languages,
    }


def _url() -> str:
    return reverse("builder:brand-guide")


def _history_url() -> str:
    return reverse("builder:brand-guide-history")


def _history_detail_url(history_id: int) -> str:
    return reverse(
        "builder:brand-guide-history-detail", kwargs={"history_id": history_id}
    )


def _restore_url(history_id: int) -> str:
    return reverse(
        "builder:brand-guide-history-restore",
        kwargs={"history_id": history_id},
    )


def _put(client: APIClient, body: dict, *, revision: str | None = "0"):
    headers = {} if revision is None else {"headers": {"If-Match": revision}}
    return client.put(_url(), body, format="json", **headers)


def _bearer(app: Client, user, scopes: list[str]) -> APIClient:
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN,
        client=app,
        user=user,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(raw)
    token.set_scopes(scopes)
    token.set_resources([RESOURCE])
    token.save()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return client


@pytest.fixture
def owner(tenant):
    return store_staff(tenant, role=TenantMembershipRole.OWNER)


@pytest.fixture
def app(tenant) -> Client:
    TenantDomain.objects.create(tenant=tenant, domain=DOMAIN, is_primary=True)
    switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)
    client = Client.objects.create(name="Claude")
    client.set_scopes(list(STAFF_CLIENT_SCOPES))
    client.save()
    return client


class TestSingletonConstraint:
    def test_second_brand_guide_row_fails_at_database(self, tenant):
        BrandGuide.objects.create(form_of_address=FormOfAddress.FORMAL)

        with pytest.raises(IntegrityError):
            BrandGuide.objects.create(form_of_address=FormOfAddress.INFORMAL)


class TestBrandGuideAPI:
    def test_get_empty_guide_returns_defaults_and_revision_zero(
        self, admin, tenant
    ):
        response = api_as(admin).get(_url())

        assert response.status_code == status.HTTP_200_OK
        assert response["ETag"] == '"0"'
        assert response.json() == {
            "revision": 0,
            "formOfAddress": "formal",
            "neverTranslate": [],
            "languages": {},
            "servedLanguages": tenant.served_locales,
            "limits": {
                "maxAboutLength": brand_guide.MAX_ABOUT_LENGTH,
                "maxToneLength": brand_guide.MAX_TONE_LENGTH,
                "maxAvoidLength": brand_guide.MAX_AVOID_LENGTH,
                "maxExamples": brand_guide.MAX_EXAMPLES,
                "maxExampleLength": brand_guide.MAX_EXAMPLE_LENGTH,
                "maxNeverTranslate": brand_guide.MAX_NEVER_TRANSLATE,
                "maxNeverTranslateLength": (
                    brand_guide.MAX_NEVER_TRANSLATE_LENGTH
                ),
            },
            "updatedAt": None,
            "updatedBy": None,
        }

    def test_roles_staff_reads_only_admin_and_owner_write(
        self, staff, admin, owner
    ):
        staff_client = api_as(staff)
        admin_client = api_as(admin)
        owner_client = api_as(owner)

        assert staff_client.get(_url()).status_code == status.HTTP_200_OK
        assert (
            _put(staff_client, _payload()).status_code
            == status.HTTP_403_FORBIDDEN
        )

        admin_save = _put(admin_client, _payload(), revision="0")
        assert admin_save.status_code == status.HTTP_200_OK
        assert admin_save["ETag"] == '"1"'
        assert admin_save.json()["revision"] == 1
        assert admin_save.json()["updatedBy"]["id"] == admin.pk

        owner_save = _put(
            owner_client, _payload(form_of_address="informal"), revision="1"
        )
        assert owner_save.status_code == status.HTTP_200_OK
        assert owner_save["ETag"] == '"2"'
        assert owner_save.json()["revision"] == 2
        assert owner_save.json()["formOfAddress"] == "informal"
        assert owner_save.json()["updatedBy"]["id"] == owner.pk

        history_id = owner_client.get(_history_url()).json()["results"][0]["id"]
        assert (
            staff_client.post(
                _restore_url(history_id), headers={"If-Match": "2"}
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

    def test_staff_reads_the_history_and_a_snapshot(self, staff, admin):
        _put(api_as(admin), _payload(), revision="0")

        listed = api_as(staff).get(_history_url())
        assert listed.status_code == status.HTTP_200_OK
        history_id = listed.json()["results"][0]["id"]
        snapshot = api_as(staff).get(_history_detail_url(history_id))
        assert snapshot.status_code == status.HTTP_200_OK
        assert snapshot.json()["revision"] == 1

    def test_history_names_a_deleted_staff_member_by_id_as_the_detail_does(
        self, admin, monkeypatch
    ):
        _put(api_as(admin), _payload(), revision="0")
        monkeypatch.setattr(brand_guide_views, "resolve_staff", lambda ids: {})

        listed = api_as(admin).get(_history_url()).json()["results"][0]
        detail = api_as(admin).get(_history_detail_url(listed["id"])).json()

        assert listed["updatedBy"] == {"id": admin.pk, "name": ""}
        assert detail["updatedBy"]["id"] == admin.pk

    def test_restore_needs_the_change_permission_not_add(self):
        assert RestoreGuidePermissions().get_required_permissions(
            "POST", BrandGuide
        ) == ["builder.change_brandguide"]

    def test_restore_of_an_unknown_version_is_not_found(self, admin):
        _put(api_as(admin), _payload(), revision="0")

        response = api_as(admin).post(
            _restore_url(999_999), headers={"If-Match": "1"}
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert BrandGuide.objects.get().revision == 1

    def test_two_first_saves_at_once_answer_the_second_a_conflict(
        self, admin, owner, monkeypatch
    ):
        """Before any guide exists the row lock locks nothing, so two first
        saves both pass the revision check; the singleton constraint
        refuses the second insert, which becomes a conflict."""
        _put(api_as(owner), _payload(), revision="0")
        real_first = QuerySet.first
        reads: list[None] = []

        def first_misses_the_row_once(queryset):
            if queryset.model is not BrandGuide:
                return real_first(queryset)
            reads.append(None)
            return None if len(reads) == 1 else real_first(queryset)

        monkeypatch.setattr(QuerySet, "first", first_misses_the_row_once)

        response = _put(api_as(admin), _payload(), revision="0")

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["code"] == "revision_conflict"
        assert response.json()["currentRevision"] == 1
        assert response.json()["updatedBy"]["id"] == owner.pk
        monkeypatch.undo()
        assert BrandGuide.history.count() == 1

    def test_ai_app_reads_with_builder_read_and_is_refused_on_write_and_restore(
        self, app, admin
    ):
        saved = _put(api_as(admin), _payload(), revision="0")
        assert saved.status_code == status.HTTP_200_OK
        history_id = (
            api_as(admin).get(_history_url()).json()["results"][0]["id"]
        )

        reader = _bearer(app, admin, [BUILDER_READ])
        assert reader.get(_url()).status_code == status.HTTP_200_OK
        assert reader.get(_history_url()).status_code == status.HTTP_200_OK

        writer = _bearer(app, admin, [BUILDER_READ, BUILDER_WRITE])
        put_response = _put(writer, _payload(), revision="1")
        assert put_response.status_code == status.HTTP_403_FORBIDDEN
        assert put_response.json()["code"] == "agent_cannot_publish"

        restore_response = writer.post(
            _restore_url(history_id), headers={"If-Match": "1"}
        )
        assert restore_response.status_code == status.HTTP_403_FORBIDDEN
        assert restore_response.json()["code"] == "agent_cannot_publish"

    def test_if_match_missing_stale_and_first_save_with_zero(self, admin):
        client = api_as(admin)

        missing = _put(client, _payload(), revision=None)
        assert missing.status_code == status.HTTP_428_PRECONDITION_REQUIRED
        assert missing.json()["code"] == "precondition_required"

        wrong_initial = _put(client, _payload(), revision="1")
        assert wrong_initial.status_code == status.HTTP_409_CONFLICT
        assert wrong_initial.json()["code"] == "revision_conflict"
        assert wrong_initial.json()["currentRevision"] == 0

        created = _put(client, _payload(), revision="0")
        assert created.status_code == status.HTTP_200_OK
        assert created["ETag"] == '"1"'

        stale = _put(client, _payload(), revision="0")
        assert stale.status_code == status.HTTP_409_CONFLICT
        assert stale.json()["code"] == "revision_conflict"
        assert stale.json()["currentRevision"] == 1
        assert stale.json()["updatedBy"]["id"] == admin.pk

        history_id = client.get(_history_url()).json()["results"][0]["id"]
        restore_missing = client.post(_restore_url(history_id))
        assert (
            restore_missing.status_code == status.HTTP_428_PRECONDITION_REQUIRED
        )
        restore_stale = client.post(
            _restore_url(history_id), headers={"If-Match": "0"}
        )
        assert restore_stale.status_code == status.HTTP_409_CONFLICT
        assert restore_stale.json()["code"] == "revision_conflict"

    def test_history_lists_newest_first_with_updated_by_and_detail_snapshot(
        self, admin, owner
    ):
        _put(api_as(admin), _payload(form_of_address="formal"), revision="0")
        _put(api_as(owner), _payload(form_of_address="informal"), revision="1")

        listed = api_as(admin).get(_history_url())
        assert listed.status_code == status.HTTP_200_OK
        results = listed.json()["results"]
        assert [row["revision"] for row in results] == [2, 1]
        assert [row["updatedBy"]["id"] for row in results] == [
            owner.pk,
            admin.pk,
        ]

        older_id = results[1]["id"]
        snapshot = api_as(admin).get(_history_detail_url(older_id))
        assert snapshot.status_code == status.HTTP_200_OK
        body = snapshot.json()
        assert body["revision"] == 1
        assert body["formOfAddress"] == "formal"
        assert body["updatedBy"]["id"] == admin.pk
        assert body["limits"]["maxToneLength"] == brand_guide.MAX_TONE_LENGTH

        assert (
            api_as(admin).get(_history_detail_url(999_999)).status_code
            == status.HTTP_404_NOT_FOUND
        )

    def test_restore_writes_new_revision_and_new_history_row(
        self, admin, owner
    ):
        _put(
            api_as(admin),
            _payload(form_of_address="formal", el_tone="Αρχικό ύφος."),
            revision="0",
        )
        _put(
            api_as(owner),
            _payload(form_of_address="informal", el_tone="Δεύτερο ύφος."),
            revision="1",
        )
        history = api_as(admin).get(_history_url()).json()["results"]
        first_id = history[1]["id"]

        restored = api_as(admin).post(
            _restore_url(first_id), headers={"If-Match": "2"}
        )

        assert restored.status_code == status.HTTP_200_OK
        assert restored["ETag"] == '"3"'
        body = restored.json()
        assert body["revision"] == 3
        assert body["formOfAddress"] == "formal"
        assert body["languages"]["el"]["tone"] == "Αρχικό ύφος."
        assert body["updatedBy"]["id"] == admin.pk

        after_history = api_as(admin).get(_history_url()).json()["results"]
        assert [row["revision"] for row in after_history] == [3, 2, 1]

    def test_restore_of_snapshot_that_no_longer_validates_writes_nothing(
        self, admin, tenant
    ):
        tenant.available_locales = ["el"]
        tenant.save(update_fields=["available_locales"])

        first = _put(
            api_as(admin),
            _payload(el_tone="Μόνο ελληνικά.", en_tone=None),
            revision="0",
        )
        assert first.status_code == status.HTTP_200_OK

        tenant.available_locales = ["el", "en"]
        tenant.save(update_fields=["available_locales"])

        second = _put(
            api_as(admin),
            _payload(el_tone="Και αγγλικά.", en_tone="English too."),
            revision="1",
        )
        assert second.status_code == status.HTTP_200_OK

        history = api_as(admin).get(_history_url()).json()["results"]
        first_id = history[1]["id"]

        refused = api_as(admin).post(
            _restore_url(first_id), headers={"If-Match": "2"}
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert refused.json()["code"] == "tone_required"
        guide = BrandGuide.objects.get()
        assert guide.revision == 2
        assert BrandGuide.history.count() == 2

    def test_get_query_count_is_fixed(self, admin, django_assert_num_queries):
        client = api_as(admin)
        # Warm Django's per-user permission cache once.
        assert client.get(_url()).status_code == status.HTTP_200_OK

        # Empty guide: BrandGuide.objects.first() only (permissions cached).
        with django_assert_num_queries(1):
            assert client.get(_url()).status_code == status.HTTP_200_OK

        _put(client, _payload(), revision="0")

        # Saved guide: BrandGuide + schema_context(public) StaffActor lookup
        # (SET search_path -> SELECT public user -> SET search_path back).
        with django_assert_num_queries(4):
            assert client.get(_url()).status_code == status.HTTP_200_OK

        # Adding more terms keeps the query count fixed at 4.
        terms = [f"Term{i}" for i in range(20)]
        larger = _put(client, _payload(never_translate=terms), revision="1")
        assert larger.status_code == status.HTTP_200_OK
        assert larger.json()["neverTranslate"] == terms
        with django_assert_num_queries(4):
            assert client.get(_url()).json()["neverTranslate"] == terms

    def test_admin_is_view_only(self, admin):
        _put(api_as(admin), _payload(), revision="0")
        guide = BrandGuide.objects.get()

        web = DjangoClient()
        web.force_login(admin, backend=PLATFORM_STAFF_BACKEND_PATH)

        change_url = reverse("admin:builder_brandguide_change", args=[guide.pk])
        add_url = reverse("admin:builder_brandguide_add")

        assert web.get(add_url).status_code == status.HTTP_403_FORBIDDEN
        assert web.get(change_url).status_code == status.HTTP_200_OK
        assert web.post(change_url, {}).status_code == status.HTTP_403_FORBIDDEN
        guide.refresh_from_db()
        assert guide.revision == 1
