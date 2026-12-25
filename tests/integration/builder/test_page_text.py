"""Integration tests for ``BuilderPageText`` release hooks and rebuild command."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest import mock

import pytest
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from builder import (
    page_text,
    published,
    scheduling,
    seeding,
    storefront,
)
from builder.models import (
    BuilderPageText,
    BuilderRelease,
    BuilderScheduledPublish,
)
from builder.services import drafts, pages, publishing
from tests.utils.builder import FakeCatalogue

pytestmark = pytest.mark.django_db


def _doc(label: str, *, seo_title: str = "") -> dict:
    doc: dict = {
        "sections": {
            "c1": {
                "type": "columns@1",
                "settings": {},
                "blocks": {
                    "col1": {
                        "type": "column@1",
                        "settings": {},
                        "blocks": {
                            "i1": {
                                "type": "item@1",
                                "settings": {"label": label},
                            }
                        },
                        "blockOrder": ["i1"],
                    }
                },
                "blockOrder": ["col1"],
            },
        },
        "order": ["c1"],
    }
    if seo_title:
        doc["settings"] = {"seoTitle": seo_title}
    return doc


def _save(
    admin, key: str, label: str, *, revision: int = 0, seo_title: str = ""
):
    return drafts.save_draft(
        admin,
        key=key,
        draft=_doc(label, seo_title=seo_title),
        i18n={},
        expected_revision=revision,
    )


def _publish(admin, *docs):
    return publishing.publish(
        admin,
        keys=[d.key for d in docs],
        reviewed={d.key: d.draft_revision for d in docs},
    )


@pytest.fixture
def pinned_fake(catalogue):
    parsed = storefront.parse_catalogue(FakeCatalogue().get("x").json())
    with mock.patch("builder.storefront.pinned_catalogue", return_value=parsed):
        yield parsed


@pytest.mark.parametrize(
    "path_name",
    [
        "publish",
        "publish_version",
        "rollback",
        "delete_page",
        "release_again",
        "scheduling.execute",
        "seed_with_content",
        "install_document",
    ],
)
def test_page_text_follows_every_release_path(
    path_name, admin, tenant, pinned_fake, features_on
):
    if path_name == "publish":
        doc = _save(admin, "page:our-story", "About Hero", seo_title="About")
        _publish(admin, doc)
        row = BuilderPageText.objects.get(
            document_key="page:our-story", language_code="el"
        )
        assert row.title == "About"
        assert row.body == "About Hero"
        assert row.name == "our-story"
        assert row.source == "page"

    elif path_name == "publish_version":
        d1 = _save(admin, "page:v", "First")
        _publish(admin, d1)
        d2 = _save(admin, "page:v", "Second", revision=d1.draft_revision)
        _publish(admin, d2)
        assert (
            BuilderPageText.objects.get(
                document_key="page:v", language_code="el"
            ).body
            == "Second"
        )
        publishing.publish_version(admin, key=d2.key, number=1)
        assert (
            BuilderPageText.objects.get(
                document_key="page:v", language_code="el"
            ).body
            == "First"
        )

    elif path_name == "rollback":
        d1 = _save(admin, "page:rb", "Original")
        r1 = _publish(admin, d1).release
        d2 = _save(admin, "page:rb", "Changed", revision=d1.draft_revision)
        _publish(admin, d2)
        assert (
            BuilderPageText.objects.get(
                document_key="page:rb", language_code="el"
            ).body
            == "Changed"
        )
        publishing.rollback(admin, release_id=r1.pk)
        assert (
            BuilderPageText.objects.get(
                document_key="page:rb", language_code="el"
            ).body
            == "Original"
        )

    elif path_name == "delete_page":
        doc = _save(admin, "page:temp", "Temporary")
        _publish(admin, doc)
        assert BuilderPageText.objects.filter(document_key="page:temp").exists()
        pages.delete_page(
            admin, key="page:temp", expected_revision=doc.draft_revision
        )
        assert not BuilderPageText.objects.filter(
            document_key="page:temp"
        ).exists()

    elif path_name == "release_again":
        doc = _save(admin, "page:ra", "Steady")
        _publish(admin, doc)
        BuilderPageText.objects.all().delete()
        publishing.release_again(note="re-release")
        assert (
            BuilderPageText.objects.get(
                document_key="page:ra", language_code="el"
            ).body
            == "Steady"
        )

    elif path_name == "scheduling.execute":
        doc = _save(admin, "page:sched", "Scheduled Copy")
        schedule = scheduling.schedule_publish(
            admin,
            keys=["page:sched"],
            reviewed={"page:sched": doc.draft_revision},
            when=timezone.now() + timedelta(hours=1),
        )
        BuilderScheduledPublish.objects.filter(pk=schedule.pk).update(
            scheduled_for=timezone.now() - timedelta(minutes=1)
        )
        assert scheduling.execute(schedule.pk, None) is not None
        assert (
            BuilderPageText.objects.get(
                document_key="page:sched", language_code="el"
            ).body
            == "Scheduled Copy"
        )

    elif path_name == "seed_with_content":
        seed = seeding.Seed(
            key="page:demo",
            data=_doc("Demo Copy", seo_title="Demo"),
            i18n={},
        )
        seeding.seed_with_content([seed], note="demo")
        assert (
            BuilderPageText.objects.get(
                document_key="page:demo", language_code="el"
            ).body
            == "Demo Copy"
        )

    elif path_name == "install_document":
        seeding.install_document(
            "page:installed",
            _doc("Installed Copy", seo_title="Installed"),
            {},
            note="install",
        )
        assert (
            BuilderPageText.objects.get(
                document_key="page:installed", language_code="el"
            ).body
            == "Installed Copy"
        )


def test_seed_store_fills_page_text_from_the_real_default_catalogue(tenant):
    # Real seed_store() runs against the pinned default.json without calling
    # the storefront; its default home.json carries no merchant-authored copy,
    # so empty-body pages are skipped. Real demo_pages content extracts text
    # cleanly against the same pinned default.json.
    release = seeding.seed_store()
    assert release is not None

    demo_dir = Path(settings.SRC_DIR) / "devtools" / "demo_pages"
    demo_seeds = [
        seed
        for seed in seeding.load_seeds(demo_dir)
        if seed.key.startswith(("page:", "template:"))
    ]
    assert demo_seeds
    default_catalogue = storefront.pinned_catalogue("default")
    extracted = [
        page_text.extract(
            seed.key,
            published.Source(seed.data, seed.i18n, 1),
            "el",
            default_catalogue,
        )
        for seed in demo_seeds
    ]
    assert any(body.strip() for _, body in extracted)


@override_settings(DEBUG=False)
def test_a_release_queues_only_changed_page_documents_once(
    admin, tenant, pinned_fake, features_on
):
    d1 = _save(admin, "page:one", "Page One")
    d2 = _save(admin, "page:two", "Page Two")
    _publish(admin, d1, d2)

    d2 = _save(
        admin, "page:two", "Page Two Updated", revision=d2.draft_revision
    )

    online = {**settings.MEILISEARCH, "OFFLINE": False, "ASYNC_INDEXING": True}
    with (
        override_settings(MEILISEARCH=online),
        mock.patch("meili.tasks.index_documents_task.apply_async") as dispatch,
    ):
        _publish(admin, d2)

    expected_pks = sorted(
        BuilderPageText.objects.filter(document_key="page:two").values_list(
            "pk", flat=True
        )
    )
    assert expected_pks
    assert dispatch.call_count == 1
    assert dispatch.call_args.kwargs["kwargs"] == {
        "app_label": "builder",
        "model_name": "builderpagetext",
        "pks": expected_pks,
    }


def test_rebuild_page_text_command_fills_rows_for_the_current_release(
    admin, tenant, pinned_fake, features_on
):
    doc = _save(admin, "page:cmd", "Command Body")
    _publish(admin, doc)
    assert BuilderRelease.objects.exists()

    BuilderPageText.objects.all().delete()
    assert not BuilderPageText.objects.exists()

    with mock.patch(
        "builder.management.commands.rebuild_page_text.Command.get_target_tenants",
        return_value=[None],
    ):
        call_command("rebuild_page_text", "--tenant", tenant.schema_name)

    row = BuilderPageText.objects.get(
        document_key="page:cmd", language_code="el"
    )
    assert row.body == "Command Body"
