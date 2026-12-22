"""The short-lived preview links an AI app shares, and which it may end."""

from __future__ import annotations

from datetime import timedelta

import pytest
from allauth.idp.oidc.models import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from agent.staff import STAFF_CLIENT_SCOPES
from builder.models import (
    BuilderPreviewLink,
)
from tests.integration.builder.agent_writes.support import HOME, bearer, save
from tests.integration.builder.conftest import api_as
from tests.utils.builder import reviewed_now
from tests.utils.openapi import assert_matches_response

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("catalogue", "features_on", "staff_ai_access"),
]


class TestAnAppSharesAPreview:
    def test_its_link_is_short_lived_credited_and_listed(
        self, admin, app, openapi_schema, settings
    ):
        settings.BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS = 600
        save(admin, "mine", 0)
        before = timezone.now()

        response = bearer(app, admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["agent"] == "Claude"
        link = BuilderPreviewLink.objects.get()
        assert (link.agent, link.created_by_staff_id) == ("Claude", admin.pk)
        assert (
            before + timedelta(seconds=600)
            <= link.expires_at
            <= timezone.now() + timedelta(seconds=600)
        )
        listed = api_as(admin).get(reverse("builder:preview-link-list")).json()
        assert [
            (item["agent"], item["createdBy"]["id"]) for item in listed
        ] == [("Claude", admin.pk)]
        assert_matches_response(
            openapi_schema, "/api/v1/builder/preview-links", listed
        )

    def test_a_persons_link_names_no_app(self, admin):
        save(admin, "mine", 0)

        response = api_as(admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        assert response.json()["agent"] is None
        assert BuilderPreviewLink.objects.get().agent == ""


class TestAnAppsPreviewLinks:
    def _share(self, client: APIClient):
        return client.post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

    def test_an_app_ends_only_its_own_links(self, admin, app):
        save(admin, "mine", 0)
        persons = api_as(admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )
        assert persons.status_code == status.HTTP_201_CREATED
        client = bearer(app, admin)
        own = self._share(client)
        assert own.status_code == status.HTTP_201_CREATED

        theirs = client.delete(
            reverse(
                "builder:preview-link-detail",
                kwargs={"pk": persons.json()["id"]},
            )
        )
        mine = client.delete(
            reverse(
                "builder:preview-link-detail", kwargs={"pk": own.json()["id"]}
            )
        )

        assert theirs.status_code == status.HTTP_404_NOT_FOUND
        assert mine.status_code == status.HTTP_204_NO_CONTENT

    def test_a_renamed_app_still_ends_its_own_links(self, admin, app):
        save(admin, "mine", 0)
        own = self._share(bearer(app, admin))
        assert own.status_code == status.HTTP_201_CREATED
        app.name = "Claude for Work"
        app.save()

        ended = bearer(app, admin).delete(
            reverse(
                "builder:preview-link-detail", kwargs={"pk": own.json()["id"]}
            )
        )

        assert ended.status_code == status.HTTP_204_NO_CONTENT

    def test_another_app_with_the_same_name_cannot_end_them(self, admin, app):
        save(admin, "mine", 0)
        own = self._share(bearer(app, admin))
        assert own.status_code == status.HTTP_201_CREATED
        namesake = Client.objects.create(name=app.name)
        namesake.set_scopes(list(STAFF_CLIENT_SCOPES))
        namesake.save()

        refused = bearer(namesake, admin).delete(
            reverse(
                "builder:preview-link-detail", kwargs={"pk": own.json()["id"]}
            )
        )

        assert refused.status_code == status.HTTP_404_NOT_FOUND
        assert BuilderPreviewLink.objects.filter(pk=own.json()["id"]).exists()

    def test_apps_have_a_limit_of_their_own(self, admin, app, settings):
        settings.BUILDER_MAX_AGENT_PREVIEW_LINKS = 1
        save(admin, "mine", 0)
        client = bearer(app, admin)
        assert self._share(client).status_code == status.HTTP_201_CREATED

        refused = self._share(client)
        person = api_as(admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert person.status_code == status.HTTP_201_CREATED
