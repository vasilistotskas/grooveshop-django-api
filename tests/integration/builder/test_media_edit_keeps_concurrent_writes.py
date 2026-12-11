"""A media edit must not overwrite what another edit of the asset committed.

Regression for #967: ``update_asset`` took the asset the view had read before
its transaction and saved the whole row, so two editors changing the focal
point and the alt text of one asset at once lost the earlier write. The edit
now locks the row (``lock_assets``) and reads it again under the lock.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status

from builder import media_services
from builder.models import MediaAsset
from tests.integration.builder.conftest import api_as
from tests.utils.concurrency import Worker, in_thread

WAIT = 10

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def asset(tenant) -> MediaAsset:
    return MediaAsset.objects.create(
        file="builder/media/race.png",
        width=40,
        height=20,
        mime="image/png",
        size_bytes=100,
    )


def _move_focal_x(asset: MediaAsset) -> None:
    MediaAsset.objects.filter(pk=asset.pk).update(focal_x=0.9)


def _patch(admin, asset: MediaAsset):
    return api_as(admin).patch(
        reverse("builder:media-detail", kwargs={"pk": asset.pk}),
        {"focalY": 0.2, "alt": {"en": "Red"}},
        format="json",
    )


def test_an_edit_keeps_a_focal_point_committed_after_it_read_the_asset(
    admin, asset
):
    errors: list[BaseException] = []
    checked_alt = media_services._checked_alt

    def commit_the_other_edit_first(alt):
        in_thread(lambda: _move_focal_x(asset), errors).finish(WAIT)
        return checked_alt(alt)

    with patch.object(
        media_services, "_checked_alt", side_effect=commit_the_other_edit_first
    ):
        response = _patch(admin, asset)

    assert errors == []
    assert response.status_code == status.HTTP_200_OK
    asset = MediaAsset.objects.get(pk=asset.pk)
    assert (asset.focal_x, asset.focal_y) == (0.9, 0.2)
    assert asset.safe_translation_getter("alt", language_code="en") == "Red"


def test_an_edit_holds_the_asset_row_until_it_commits(admin, asset):
    errors: list[BaseException] = []
    blocked = False
    writer: Worker | None = None
    set_alt = media_services._set_alt

    def start_the_other_edit(target, alt):
        nonlocal blocked, writer
        writer = in_thread(lambda: _move_focal_x(asset), errors)
        blocked = writer.blocked_within(WAIT)
        return set_alt(target, alt)

    with patch.object(
        media_services, "_set_alt", side_effect=start_the_other_edit
    ):
        response = _patch(admin, asset)
    assert writer is not None
    writer.finish(WAIT)

    assert errors == []
    assert response.status_code == status.HTTP_200_OK
    assert blocked, "the other edit was not blocked by the asset's row lock"
    asset = MediaAsset.objects.get(pk=asset.pk)
    assert (asset.focal_x, asset.focal_y) == (0.9, 0.2)
    assert asset.safe_translation_getter("alt", language_code="en") == "Red"


def test_an_edit_of_an_asset_deleted_meanwhile_answers_404(admin, asset):
    errors: list[BaseException] = []
    checked_alt = media_services._checked_alt

    def delete_first(alt):
        in_thread(
            lambda: MediaAsset.objects.filter(pk=asset.pk).delete(), errors
        ).finish(WAIT)
        return checked_alt(alt)

    with patch.object(media_services, "_checked_alt", side_effect=delete_first):
        response = _patch(admin, asset)

    assert errors == []
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "not_found"
    assert not MediaAsset.objects.filter(pk=asset.pk).exists()
