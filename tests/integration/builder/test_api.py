"""The builder's staff API and the public read of the current release."""

from __future__ import annotations

import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from builder import storefront
from core.api.parsers import MAX_JSON_DEPTH
from tests.integration.builder.conftest import api_as
from tests.utils.builder import document, hero, reviewed_now, section
from tests.utils.json_bodies import nested_objects
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

HOME = "template:home"


def draft_url(key: str = HOME) -> str:
    return reverse("builder:document-draft", kwargs={"key": key})


def put(client, body, *, revision="0", key: str = HOME):
    headers = {} if revision is None else {"headers": {"If-Match": revision}}
    return client.put(draft_url(key), body, format="json", **headers)


def body_of(*sections, i18n=None):
    return {"draft": document(*sections), "i18n": i18n or {}}


def deep_body(field: str, depth: int) -> str:
    """A raw draft save *depth* levels deep, the excess inside *field*: the
    body is one level, *field*'s object the next."""
    inner = nested_objects(depth - 2)
    bodies = {
        "draft": '{"draft":{"sections":{},"order":[],"extra":%s},"i18n":{}}',
        "i18n": '{"draft":{"sections":{},"order":[]},"i18n":{"en":%s}}',
    }
    return bodies[field] % inner


@pytest.fixture
def client(admin, catalogue, features_on):
    return api_as(admin)


class TestDraft:
    def test_the_content_travels_without_being_recased(self, client):
        sent = body_of(("hero_1", hero(productId=4)))

        response = put(client, sent)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["draft"] == sent["draft"]
        assert response["ETag"] == '"1"'
        assert response.json()["draftRevision"] == 1

        again = client.get(
            reverse("builder:document-detail", kwargs={"key": HOME})
        )
        assert again.json()["draft"] == sent["draft"]
        assert again["ETag"] == '"1"'

    def test_the_overlay_keeps_its_key(self, client):
        sent = body_of(
            ("hero_1", hero("Καλώς")),
            i18n={"en": {"hero_1": {"/title": "Welcome"}}},
        )

        response = put(client, sent)

        assert response.json()["i18n"] == sent["i18n"]

    def test_if_match_is_required_and_must_be_a_number(self, client):
        missing = put(client, body_of(("a", hero())), revision=None)
        junk = put(client, body_of(("a", hero())), revision="abc")

        assert missing.status_code == status.HTTP_428_PRECONDITION_REQUIRED
        assert missing.json()["code"] == "precondition_required"
        assert junk.status_code == status.HTTP_400_BAD_REQUEST
        assert junk.json()["code"] == "invalid_revision"

    def test_a_revision_too_long_to_be_a_number_is_refused_like_junk(
        self, client
    ):
        response = put(client, body_of(("a", hero())), revision="9" * 5000)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "invalid_revision"

    @pytest.mark.parametrize("header", ['"1"', 'W/"1"', "1"])
    def test_every_spelling_of_the_etag_is_understood(self, client, header):
        put(client, body_of(("a", hero())))

        response = put(client, body_of(("a", hero("Other"))), revision=header)

        assert response.status_code == status.HTTP_200_OK

    def test_a_conflict_names_the_current_revision_and_who_saved(
        self, client, admin
    ):
        put(client, body_of(("a", hero())))
        put(client, body_of(("a", hero("two"))), revision="1")

        response = put(client, body_of(("a", hero("mine"))), revision="1")

        assert response.status_code == status.HTTP_409_CONFLICT
        body = response.json()
        assert body["code"] == "revision_conflict"
        assert body["currentRevision"] == 2
        assert body["updatedBy"]["id"] == admin.pk

    def test_problems_are_listed_with_pointers_and_codes(self, client):
        response = put(
            client,
            body_of(
                ("a", section("hero@2", {})),
                ("b", section("nothing@1")),
            ),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == "invalid_document"
        assert {(e["path"], e["code"]) for e in body["errors"]} == {
            ("/sections/a/settings", "invalid_settings"),
            ("/sections/b/type", "unknown_block_type"),
        }

    @pytest.mark.parametrize(
        ("field", "path"), [("draft", "/extra"), ("i18n", "/i18n/en/a")]
    )
    def test_a_body_at_the_depth_bound_reaches_the_validator(
        self, client, field, path
    ):
        response = client.put(
            draft_url(),
            deep_body(field, MAX_JSON_DEPTH),
            content_type="application/json",
            headers={"If-Match": "0"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == "invalid_document"
        assert [e["path"] for e in body["errors"]] == [path]

    @pytest.mark.parametrize("depth", [MAX_JSON_DEPTH + 1, 950, 1200, 5000])
    @pytest.mark.parametrize("field", ["draft", "i18n"])
    def test_a_body_past_the_depth_bound_is_refused_unread(
        self, client, field, depth
    ):
        response = client.put(
            draft_url(),
            deep_body(field, depth),
            content_type="application/json",
            headers={"If-Match": "0", "Accept-Language": "en"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "detail": "The JSON body is nested too deeply.",
            "code": "json_too_deep",
        }

    def test_the_body_must_have_a_draft(self, client):
        response = put(client, {"i18n": {}})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "draft" in response.json()["fields"]

    def test_an_unreachable_storefront_is_a_503(self, client, catalogue):
        catalogue.status = 502

        response = put(client, body_of(("a", hero())))

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "storefront_unavailable"


class TestLifecycle:
    def test_checkpoint_versions_restore_discard(self, client):
        put(client, body_of(("a", hero("one"))))
        checkpoint = client.post(
            reverse("builder:document-checkpoint", kwargs={"key": HOME}),
            {"note": "first"},
            format="json",
        )
        put(client, body_of(("a", hero("two"))), revision="1")

        versions = client.get(
            reverse("builder:version-list", kwargs={"key": HOME})
        )
        detail = client.get(
            reverse("builder:version-detail", kwargs={"key": HOME, "number": 1})
        )
        restored = client.post(
            reverse(
                "builder:version-restore", kwargs={"key": HOME, "number": 1}
            ),
            headers={"If-Match": "2"},
        )
        discarded = client.post(
            reverse("builder:document-discard", kwargs={"key": HOME}),
            headers={"If-Match": "3"},
        )

        assert checkpoint.status_code == status.HTTP_201_CREATED
        assert checkpoint.json()["note"] == "first"
        assert versions.json()["results"][0]["number"] == 1
        assert (
            detail.json()["data"]["sections"]["a"]["settings"]["title"] == "one"
        )
        assert (
            restored.json()["draft"]["sections"]["a"]["settings"]["title"]
            == "one"
        )
        assert discarded.json()["draftRevision"] == 4

    def test_a_restore_is_listed_with_the_version_it_restores(self, client):
        put(client, body_of(("a", hero("one"))))
        client.post(
            reverse("builder:document-checkpoint", kwargs={"key": HOME}),
            format="json",
        )
        put(client, body_of(("a", hero("two"))), revision="1")
        client.post(
            reverse("builder:document-checkpoint", kwargs={"key": HOME}),
            format="json",
        )

        client.post(
            reverse(
                "builder:version-restore", kwargs={"key": HOME, "number": 1}
            ),
            headers={"If-Match": "2"},
        )
        listed = client.get(
            reverse("builder:version-list", kwargs={"key": HOME})
        ).json()["results"]

        assert [
            (v["number"], v["kind"], v["restoredFrom"]) for v in listed
        ] == [
            (3, "restore", 1),
            (2, "checkpoint", None),
            (1, "checkpoint", None),
        ]

    def test_publish_lists_releases_and_rolls_back(self, client):
        put(client, body_of(("a", hero("one"))))
        first = client.post(
            reverse("builder:publish"),
            {
                "documents": [HOME],
                "note": "v1",
                "revisions": reviewed_now(HOME),
            },
            format="json",
        )
        put(client, body_of(("a", hero("two"))), revision="1")
        client.post(
            reverse("builder:publish"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        releases = client.get(reverse("builder:release-list"))
        rolled = client.post(
            reverse("builder:rollback"),
            {"release": first.json()["id"]},
            format="json",
        )
        listing = client.get(reverse("builder:document-list"))

        assert first.status_code == status.HTTP_201_CREATED
        assert first.json()["note"] == "v1"
        assert [r["number"] for r in releases.json()["results"]] == [2, 1]
        assert rolled.status_code == status.HTTP_201_CREATED
        assert rolled.json()["rolledBackFrom"] == 1
        (row,) = listing.json()["results"]
        assert row["key"] == HOME
        assert row["publishedVersion"] == 1
        assert row["hasUnpublishedChanges"] is True

    def test_a_failed_publish_names_the_document(self, client):
        client.put(
            draft_url("group:header"),
            body_of(("n", section("announcement@1", {"text": "x"}))),
            format="json",
            headers={"If-Match": "0"},
        )
        put(client, body_of(("a", hero(productId=987654))))

        response = client.post(
            reverse("builder:publish"),
            {
                "documents": [HOME, "group:header"],
                "revisions": reviewed_now(HOME, "group:header"),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert [
            (e["document"], e["code"]) for e in response.json()["errors"]
        ] == [(HOME, "reference_not_found")]

    def test_a_page_is_deleted_with_if_match(self, client):
        banner = body_of(("b", section("banner@1", {"text": "x"})))
        put(client, banner, key="page:our-story")
        url = reverse(
            "builder:document-detail", kwargs={"key": "page:our-story"}
        )

        refused = client.delete(url)
        deleted = client.delete(url, headers={"If-Match": "1"})

        assert refused.status_code == status.HTTP_428_PRECONDITION_REQUIRED
        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        assert client.get(url).status_code == status.HTTP_404_NOT_FOUND

    def test_the_list_can_be_narrowed_by_kind(self, client):
        put(client, body_of(("a", hero())))
        put(
            client,
            body_of(("n", section("announcement@1", {"text": "x"}))),
            key="group:header",
        )

        response = client.get(
            reverse("builder:document-list"), {"kind": "group"}
        )

        assert [r["key"] for r in response.json()["results"]] == [
            "group:header"
        ]

    def test_an_unknown_kind_is_refused_not_ignored(self, client):
        response = client.get(
            reverse("builder:document-list"), {"kind": "layout"}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == "invalid_kind"
        assert body["param"] == "kind"


class TestWhoMay:
    def test_staff_may_look_but_not_touch(
        self, admin, staff, catalogue, features_on
    ):
        put(api_as(admin), body_of(("a", hero())))
        reader = api_as(staff)
        before = {
            "list": reader.get(reverse("builder:document-list")),
            "detail": reader.get(
                reverse("builder:document-detail", kwargs={"key": HOME})
            ),
            "releases": reader.get(reverse("builder:release-list")),
        }
        writes = [
            put(reader, body_of(("a", hero("x"))), revision="1"),
            reader.post(
                reverse("builder:publish"),
                {"documents": [HOME], "revisions": reviewed_now(HOME)},
                format="json",
            ),
            reader.post(
                reverse("builder:rollback"), {"release": 1}, format="json"
            ),
            reader.post(
                reverse("builder:document-checkpoint", kwargs={"key": HOME}),
                {},
                format="json",
            ),
        ]

        assert {r.status_code for r in before.values()} == {status.HTTP_200_OK}
        assert {r.status_code for r in writes} == {status.HTTP_403_FORBIDDEN}

    def test_a_shopper_and_a_visitor_may_do_nothing(
        self, catalogue, features_on
    ):
        shopper = api_as(UserAccountFactory())
        visitor = APIClient()

        for who in (shopper, visitor):
            assert who.get(reverse("builder:document-list")).status_code in (
                status.HTTP_401_UNAUTHORIZED,
                status.HTTP_403_FORBIDDEN,
            )
            assert put(who, body_of(("a", hero()))).status_code in (
                status.HTTP_401_UNAUTHORIZED,
                status.HTTP_403_FORBIDDEN,
            )


class TestPublishedRead:
    @pytest.fixture
    def released(self, client, catalogue):
        cache.clear()
        put(
            client,
            body_of(
                ("hero_1", hero("Καλώς ήρθατε", body="<p>ελ</p>")),
                (
                    "banner_1",
                    section("banner@1", {"text": "κρυφό"}, disabled=True),
                ),
                (
                    "banner_2",
                    section("banner@1", {"text": "Μπάνερ"}),
                ),
                i18n={
                    "en": {
                        "hero_1": {"/title": "Welcome", "/body": "<p>en</p>"},
                        "banner_2": {"/text": "Banner"},
                    }
                },
            ),
        )
        client.put(
            draft_url("group:header"),
            body_of(("ann", section("announcement@1", {"text": "Sale"}))),
            format="json",
            headers={"If-Match": "0"},
        )
        client.put(
            draft_url("theme"),
            body_of(("t", section("theme@1", {"radius": "lg"}))),
            format="json",
            headers={"If-Match": "0"},
        )
        client.post(
            reverse("builder:publish"),
            {
                "documents": [HOME, "group:header", "theme"],
                "revisions": reviewed_now(HOME, "group:header", "theme"),
            },
            format="json",
        )
        return client

    def read(self, page="home", locale=None):
        query = {"locale": locale} if locale else {}
        return APIClient().get(
            reverse("builder:published", kwargs={"page_key": page}), query
        )

    def test_it_resolves_the_default_language_and_drops_disabled_nodes(
        self, released
    ):
        response = self.read(locale="el")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["release"] == 1
        assert body["locale"] == "el"
        assert body["page"]["key"] == HOME
        assert body["page"]["order"] == ["hero_1", "banner_2"]
        assert body["page"]["sections"]["hero_1"]["settings"]["title"] == (
            "Καλώς ήρθατε"
        )
        assert "banner_1" not in body["page"]["sections"]
        assert body["theme"]["sections"]["t"]["settings"] == {"radius": "lg"}
        assert list(body["groups"]) == ["header"]
        assert "disabled" not in body["page"]["sections"]["hero_1"]

    def test_it_merges_the_overlay_for_the_language_asked(self, released):
        body = self.read(locale="en").json()

        sections = body["page"]["sections"]
        assert sections["hero_1"]["settings"]["title"] == "Welcome"
        assert sections["hero_1"]["settings"]["body"] == "<p>en</p>"
        assert sections["banner_2"]["settings"]["text"] == "Banner"

    def test_an_unknown_language_is_the_default_one(self, released):
        assert self.read(locale="fr").json()["locale"] == "el"
        assert (
            self.read().json()["page"]["sections"]["banner_2"]["settings"][
                "text"
            ]
            == "Μπάνερ"
        )

    def test_a_non_greek_default_store_answers_in_its_own_default(
        self, released, tenant
    ):
        tenant.default_locale = "en"
        tenant.available_locales = ["en"]
        tenant.save(update_fields=["default_locale", "available_locales"])

        omitted = self.read().json()
        unserved = self.read(locale="el").json()

        assert omitted["locale"] == "en"
        assert (
            omitted["page"]["sections"]["hero_1"]["settings"]["title"]
            == "Welcome"
        )
        assert (
            omitted["page"]["sections"]["banner_2"]["settings"]["text"]
            == "Banner"
        )
        assert unserved["locale"] == "en"
        assert (
            unserved["page"]["sections"]["hero_1"]["settings"]["title"]
            == "Welcome"
        )

    def test_the_draft_is_never_what_is_served(self, released):
        put(released, body_of(("hero_1", hero("DRAFT"))), revision="1")

        body = self.read(locale="el").json()

        assert body["page"]["sections"]["hero_1"]["settings"]["title"] == (
            "Καλώς ήρθατε"
        )

    def test_a_new_release_is_served_at_once(self, released, tenant):
        self.read(locale="el")
        put(released, body_of(("hero_1", hero("v2"))), revision="1")
        released.post(
            reverse("builder:publish"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )
        # Every request loads the store row afresh; this suite binds one.
        tenant.refresh_from_db()

        body = self.read(locale="el").json()

        assert body["release"] == 2
        assert body["page"]["sections"]["hero_1"]["settings"]["title"] == "v2"

    def test_a_page_wins_over_a_template_of_the_same_name(
        self, released, catalogue
    ):
        """A page made before its name was one of the storefront's types."""
        later = catalogue.templates, catalogue.reserved_segments
        catalogue.templates, catalogue.reserved_segments = ["about"], []
        storefront.clear_catalogue_cache()
        released.put(
            draft_url("page:home"),
            body_of(("b", section("banner@1", {"text": "page"}))),
            format="json",
            headers={"If-Match": "0"},
        )
        catalogue.templates, catalogue.reserved_segments = later
        storefront.clear_catalogue_cache()
        released.post(
            reverse("builder:publish"),
            {
                "documents": ["page:home"],
                "revisions": reviewed_now("page:home"),
            },
            format="json",
        )

        assert self.read().json()["page"]["key"] == "page:home"

    def test_something_unreleased_is_a_404(self, released):
        response = self.read("product")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "page_not_published"

    def test_a_store_with_no_release_is_a_404(
        self, tenant, catalogue, features_on
    ):
        cache.clear()

        assert self.read().status_code == status.HTTP_404_NOT_FOUND

    def test_a_warm_read_does_not_touch_the_database(
        self, released, django_assert_num_queries
    ):
        self.read(locale="el")

        with django_assert_num_queries(0):
            response = self.read(locale="el")

        assert response.status_code == status.HTTP_200_OK


class TestRootSettingsInThePublishedRead:
    def test_a_pages_seo_is_resolved_for_the_locale(
        self, admin, catalogue, features_on
    ):
        cache.clear()
        client = api_as(admin)
        draft = {
            **document(("a", section("banner@1", {"text": "x"}))),
            "settings": {"seoTitle": "Σπίτι", "seoKeywords": "κλειδί"},
        }
        client.put(
            draft_url("page:our-story"),
            {
                "draft": draft,
                "i18n": {"en": {"@document": {"/seoTitle": "Home"}}},
            },
            format="json",
            headers={"If-Match": "0"},
        )
        client.post(
            reverse("builder:publish"),
            {
                "documents": ["page:our-story"],
                "revisions": reviewed_now("page:our-story"),
            },
            format="json",
        )
        read = APIClient()

        el = read.get(
            reverse("builder:published", kwargs={"page_key": "our-story"}),
            {"locale": "el"},
        ).json()["page"]
        en = read.get(
            reverse("builder:published", kwargs={"page_key": "our-story"}),
            {"locale": "en"},
        ).json()["page"]

        assert el["settings"] == {"seoTitle": "Σπίτι", "seoKeywords": "κλειδί"}
        assert en["settings"] == {"seoTitle": "Home", "seoKeywords": "κλειδί"}


class TestPublishedIndex:
    @pytest.fixture
    def released(self, admin, catalogue, features_on):
        cache.clear()
        client = api_as(admin)

        def put(key, body):
            client.put(
                draft_url(key),
                body,
                format="json",
                headers={"If-Match": "0"},
            )

        banner = section("banner@1", {"text": "Μπάνερ"})
        put(
            HOME,
            body_of(
                ("a", banner),
                i18n={"en": {"a": {"/text": "Banner"}}},
            ),
        )
        put("page:our-story", body_of(("b", banner)))
        put(
            "group:header",
            body_of(("n", section("announcement@1", {"text": "Sale"}))),
        )
        put("theme", body_of(("t", section("theme@1", {"radius": "lg"}))))
        client.post(
            reverse("builder:publish"),
            {
                "documents": [HOME, "page:our-story", "group:header", "theme"],
                "revisions": reviewed_now(
                    HOME, "page:our-story", "group:header", "theme"
                ),
            },
            format="json",
        )
        # A draft nobody released.
        put("template:contact", body_of(("c", banner)))
        return client

    def read(self, locale=None):
        return APIClient().get(
            reverse("builder:published-index"),
            {"locale": locale} if locale else {},
        )

    def test_it_answers_the_chrome_and_the_pages_of_the_release(self, released):
        response = self.read("el")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["release"] == 1
        assert body["locale"] == "el"
        assert body["theme"]["sections"]["t"]["settings"] == {"radius": "lg"}
        assert list(body["groups"]) == ["header"]
        assert [(p["key"], p["kind"]) for p in body["pages"]] == [
            ("our-story", "page"),
            ("home", "template"),
        ]
        assert all(p["updatedAt"].startswith("20") for p in body["pages"])
        assert "page" not in body

    def test_a_draft_is_not_a_page_of_the_release(self, released):
        keys = [p["key"] for p in self.read().json()["pages"]]

        assert "contact" not in keys

    def test_a_non_greek_default_store_index_answers_in_its_own_default(
        self, released, tenant
    ):
        tenant.default_locale = "en"
        tenant.available_locales = ["en"]
        tenant.save(update_fields=["default_locale", "available_locales"])

        body = self.read().json()

        assert body["locale"] == "en"
        assert body["release"] == 1

    def test_the_groups_are_resolved_for_the_locale(self, released):
        released.put(
            draft_url("group:header"),
            body_of(
                ("n", section("announcement@1", {"text": "Έκπτωση"})),
                i18n={"en": {"n": {"/text": "Sale"}}},
            ),
            format="json",
            headers={"If-Match": "1"},
        )
        released.post(
            reverse("builder:publish"),
            {
                "documents": ["group:header"],
                "revisions": reviewed_now("group:header"),
            },
            format="json",
        )

        en = self.read("en").json()["groups"]["header"]["sections"]["n"]
        el = self.read("el").json()["groups"]["header"]["sections"]["n"]

        assert en["settings"]["text"] == "Sale"
        assert el["settings"]["text"] == "Έκπτωση"

    def test_a_store_with_no_release_is_an_empty_answer_not_a_404(
        self, tenant, catalogue, features_on
    ):
        cache.clear()

        response = self.read()

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "release": 0,
            "locale": "el",
            "theme": None,
            "groups": {},
            "pages": [],
            "embeddedVideos": [],
        }

    def test_a_warm_read_does_not_touch_the_database(
        self, released, django_assert_num_queries
    ):
        self.read("el")

        with django_assert_num_queries(0):
            response = self.read("el")

        assert response.status_code == status.HTTP_200_OK

    def test_a_new_release_is_served_at_once(self, released, tenant):
        self.read("el")
        released.put(
            draft_url("page:our-story"),
            body_of(("b", section("banner@1", {"text": "v2"}))),
            format="json",
            headers={"If-Match": "1"},
        )
        released.post(
            reverse("builder:publish"),
            {
                "documents": ["page:our-story"],
                "revisions": reviewed_now("page:our-story"),
            },
            format="json",
        )
        tenant.refresh_from_db()

        assert self.read("el").json()["release"] == 2
