"""YouTube video details, in two real store schemas: they are fetched into the
store whose post was saved, whatever the connection is on by the commit, and
one store's refresh neither reads nor drops another's. A key or quota problem,
the same for both, is reported once."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)

from blog.models import BlogPost
from tests.utils.youtube import (
    OTHER_VIDEO,
    VIDEO,
    embed,
    forget_reports,
    item,
    listed,
    refused,
)
from videos.models import EmbeddedVideo, YouTubeVideo
from videos.tasks import refresh_youtube_videos

pytestmark = pytest.mark.django_db


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b, settings):
    settings.YOUTUBE_DATA_API_KEY = "key"
    yield mt_tenant, mt_tenant_b

    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            BlogPost.objects.all().delete()
            YouTubeVideo.objects.all().delete()
            EmbeddedVideo.objects.all().delete()


@pytest.fixture
def youtube():
    def every_video(url, *, params, **kwargs):
        return listed(*(item(i) for i in params["id"].split(",")))

    with patch("videos.youtube.requests.get", side_effect=every_video) as get:
        yield get


def _save_post(body: str) -> None:
    post = BlogPost(slug="post")
    post.set_current_language("el")
    post.title = "Title"
    post.body = body
    post.save()


def _ids(tenant) -> list[str]:
    with tenant_context(tenant):
        return list(YouTubeVideo.objects.values_list("video_id", flat=True))


def _statuses(tenant) -> dict[str, bool | None]:
    with tenant_context(tenant):
        return dict(
            EmbeddedVideo.objects.values_list("video_id", "made_for_kids")
        )


def test_the_details_go_to_the_store_that_saved_the_post(
    two_stores, youtube, django_capture_on_commit_callbacks
):
    store, other = two_stores

    with django_capture_on_commit_callbacks(execute=True):
        with tenant_context(store):
            _save_post(embed(VIDEO))
        # The commit hook runs here, back on the public schema.
        assert youtube.call_count == 0

    assert (_ids(store), _statuses(store)) == ([VIDEO], {VIDEO: False})
    assert (_ids(other), _statuses(other)) == ([], {})


def test_one_stores_refresh_leaves_the_others_alone(
    two_stores, youtube, django_capture_on_commit_callbacks
):
    store, other = two_stores
    with django_capture_on_commit_callbacks(execute=True):
        for tenant, video_id in ((store, VIDEO), (other, OTHER_VIDEO)):
            with tenant_context(tenant):
                _save_post(embed(video_id))
    long_ago = datetime(2024, 1, 1, tzinfo=UTC)
    with tenant_context(other):
        YouTubeVideo.objects.update(fetched_at=long_ago)
    youtube.reset_mock()

    with tenant_context(store):
        refresh_youtube_videos.apply_async()

    assert youtube.call_args.kwargs["params"]["id"] == VIDEO
    assert _ids(store) == [VIDEO]
    assert _ids(other) == [OTHER_VIDEO]
    with tenant_context(other):
        assert YouTubeVideo.objects.get().fetched_at == long_ago


def test_a_refused_key_is_reported_once_for_all_stores(
    two_stores, youtube, caplog, django_capture_on_commit_callbacks
):
    caplog.set_level(logging.INFO, logger="videos.youtube")
    with schema_context(get_public_schema_name()):
        forget_reports()
    with django_capture_on_commit_callbacks(execute=False):
        for tenant in two_stores:
            with tenant_context(tenant):
                _save_post(embed(VIDEO))
    youtube.side_effect = lambda *args, **kwargs: refused(403, "forbidden")

    for tenant in two_stores:
        with tenant_context(tenant):
            refresh_youtube_videos.apply_async()

    with schema_context(get_public_schema_name()):
        forget_reports()
    assert youtube.call_count == 2
    assert [
        record.levelno
        for record in caplog.records
        if record.name == "videos.youtube"
    ] == [logging.ERROR, logging.INFO]
