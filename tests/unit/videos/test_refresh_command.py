"""``manage.py refresh_youtube_videos``."""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import pytest
from django import db
from django.core.management import CommandError, call_command

from blog.models import BlogPost
from tenant.models import Tenant
from tests.utils.staff import store_tenant
from tests.utils.youtube import OTHER_VIDEO, VIDEO, embed, item, listed, refused
from videos import texts
from videos.models import EmbeddedVideo

pytestmark = pytest.mark.django_db

GET = "videos.youtube.requests.get"


@pytest.fixture(autouse=True)
def _a_post_with_two_videos(settings):
    post = BlogPost(slug="post")
    post.set_current_language("el")
    post.title = "Title"
    post.body = embed(VIDEO) + embed(OTHER_VIDEO)
    with patch("videos.signals.fetch_new_youtube_videos"):
        post.save()
    settings.YOUTUBE_DATA_API_KEY = "key"


def _run(**options) -> str:
    out = StringIO()
    call_command("refresh_youtube_videos", stdout=out, **options)
    return out.getvalue()


@pytest.fixture
def stores():
    """Every active store, the test database's own among them. The main suite
    has one schema, so each store's run reads the same rows."""
    store_tenant("videos_one")
    store_tenant("videos_two")
    return list(Tenant.objects.active())


def test_a_dry_run_counts_and_asks_and_writes_nothing(stores):
    with patch(GET) as get:
        said = _run(all_tenants=True, dry_run=True)

    assert get.call_count == 0
    assert not EmbeddedVideo.objects.exists()
    assert said.count(
        "Embedded: 2. Made For Kids: 0, not: 0, not known: 2.\n"
        "  blog.BlogPostTranslation: 2\n"
    ) == len(stores)


def test_it_fills_the_statuses_and_says_so(stores):
    answer = listed(item(VIDEO, status__madeForKids=True), item(OTHER_VIDEO))
    with patch(GET, return_value=answer):
        said = _run(tenant=stores[0].schema_name)

    assert "Embedded: 2. Made For Kids: 1, not: 1, not known: 0.\n" in said
    assert dict(EmbeddedVideo.objects.values_list("pk", "made_for_kids")) == {
        VIDEO: True,
        OTHER_VIDEO: False,
    }


def test_a_store_that_fails_leaves_the_others_and_fails_the_run(stores):
    answers = [
        refused(403, "forbidden"),
        *[listed(item(VIDEO))] * (len(stores) - 1),
    ]
    with (
        patch(GET, side_effect=answers) as get,
        pytest.raises(CommandError) as raised,
    ):
        _run(all_tenants=True)

    assert get.call_count == len(stores)
    assert str(raised.value) == (
        f"Failed for {stores[0].schema_name}: Google refused "
        "YOUTUBE_DATA_API_KEY (403 forbidden)"
    )
    assert EmbeddedVideo.objects.get(pk=VIDEO).made_for_kids is False


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry run", "refresh"])
def test_a_store_whose_texts_cannot_be_read_leaves_the_others(stores, dry_run):
    first, *others = [store.schema_name for store in stores]
    read = texts.embedded_videos

    def unreadable_in_the_first():
        if db.connection.schema_name == first:
            raise RuntimeError("no such column")
        return read()

    out = StringIO()
    answer = listed(item(VIDEO), item(OTHER_VIDEO))
    with (
        patch(GET, return_value=answer) as get,
        patch.object(texts, "embedded_videos", unreadable_in_the_first),
        pytest.raises(CommandError) as raised,
    ):
        call_command(
            "refresh_youtube_videos",
            stdout=out,
            all_tenants=True,
            dry_run=dry_run,
        )

    assert str(raised.value) == f"Failed for {first}: no such column"
    assert out.getvalue().count("Embedded: 2.") == len(others)
    assert get.call_count == (0 if dry_run else len(others))
