"""An AI app reads the media library and never changes it."""

from __future__ import annotations

import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image
from rest_framework import status

from builder import media_services
from builder.models import (
    MediaAsset,
)
from tenant.enum import TenantMembershipRole
from tests.integration.builder.agent_writes.support import READ_ONLY, bearer
from tests.integration.builder.conftest import api_as
from tests.utils.openapi import assert_matches_response
from tests.utils.staff import store_staff

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("catalogue", "features_on", "staff_ai_access"),
]


def png(name: str = "red.png") -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), "image/png")


@pytest.fixture
def asset(admin) -> MediaAsset:
    return media_services.create_asset(admin, upload=png()).asset


class TestTheMediaLibrary:
    def test_an_app_reads_it_with_the_read_scope(
        self, staff, app, asset, openapi_schema
    ):
        client = bearer(app, staff, READ_ONLY)

        listed = client.get(reverse("builder:media-list"))
        one = client.get(
            reverse("builder:media-detail", kwargs={"pk": asset.pk})
        )

        assert listed.status_code == status.HTTP_200_OK
        assert [item["id"] for item in listed.json()["results"]] == [asset.pk]
        assert one.status_code == status.HTTP_200_OK
        assert_matches_response(
            openapi_schema, "/api/v1/builder/media/{id}", one.json()
        )

    @pytest.mark.parametrize(
        "call",
        [
            lambda pk: ("post", "builder:media-list", {}, {"file": png()}),
            lambda pk: (
                "post",
                "builder:media-import",
                {},
                {"url": "/img/red.png"},
            ),
            lambda pk: (
                "patch",
                "builder:media-detail",
                {"pk": pk},
                {"focalX": 0.1},
            ),
            lambda pk: ("delete", "builder:media-detail", {"pk": pk}, None),
        ],
        ids=["upload", "import", "change", "delete"],
    )
    def test_every_change_is_refused_even_to_an_owners_app(
        self, tenant, app, asset, call
    ):
        owner = store_staff(tenant, role=TenantMembershipRole.OWNER)
        method, name, kwargs, body = call(asset.pk)

        response = getattr(bearer(app, owner), method)(
            reverse(name, kwargs=kwargs),
            body,
            format="multipart" if name == "builder:media-list" else "json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "agent_cannot_change_media"
        asset.refresh_from_db()
        assert (MediaAsset.objects.count(), asset.focal_x) == (1, 0.5)

    def test_a_person_still_changes_it(self, admin, asset):
        response = api_as(admin).patch(
            reverse("builder:media-detail", kwargs={"pk": asset.pk}),
            {"focalX": 0.1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
