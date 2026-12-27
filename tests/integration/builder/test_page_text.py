"""Integration tests for ``BuilderPageText`` release hooks and rebuild command."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.db.models.signals import post_save
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_tenants.utils import schema_context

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
from builder.services import drafts, pages, publishing, releases
from tenant.enum import SuspendedReason
from tenant.lifecycle import suspend_tenant
from tenant.models import Tenant
from tests.utils.builder import FakeCatalogue
from tests.utils.staff import store_tenant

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


def _read_with() -> str:
    """The catalogue the current release says its page texts were read with."""
    release = releases.current_release()
    assert release is not None
    return release.page_text_catalogue_hash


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
    assert _read_with() == pinned_fake.hash


def _callout_block() -> dict:
    return {
        "type": "callout",
        "version": 1,
        "accepts": [1],
        "schema": {
            "type": "object",
            "properties": {"heading": {"type": "string", "maxLength": 100}},
            "required": ["heading"],
            "additionalProperties": False,
        },
        "translatable": ["/heading"],
        "refs": {},
        "linkRefs": [],
        "limits": {},
        "children": {"allowed": []},
        "kinds": ["section"],
    }


def _callout_doc(heading: str, *, label: str = "") -> dict:
    sections: dict = {
        "k1": {
            "type": "callout@1",
            "settings": {"heading": heading},
        }
    }
    order = ["k1"]
    if label:
        base = _doc(label)
        sections = {**base["sections"], **sections}
        order = [*base["order"], *order]
    return {"sections": sections, "order": order}


@override_settings(DEBUG=False)
def test_catalogue_refresh_rebuilds_new_block_text_without_publish(
    admin, tenant, catalogue, features_on
):
    # Storefront already has the new ``callout@1`` block, while Django's
    # pinned catalogue is still the older copy without it.
    old_pinned = storefront.parse_catalogue(FakeCatalogue().get("x").json())
    catalogue.blocks.append(_callout_block())
    catalogue.hash = "catalogue-hash-2"
    storefront.clear_catalogue_cache()
    new_pinned = storefront.parse_catalogue(catalogue.get("x").json())

    with mock.patch(
        "builder.storefront.pinned_catalogue", return_value=old_pinned
    ):
        known = _save(admin, "page:known", "Steady Copy")
        only_new = drafts.save_draft(
            admin,
            key="page:only-new",
            draft=_callout_doc("Fresh Callout"),
            i18n={},
            expected_revision=0,
        )
        mixed = drafts.save_draft(
            admin,
            key="page:mixed",
            draft=_callout_doc("Mixed Callout", label="Existing Item"),
            i18n={},
            expected_revision=0,
        )
        _publish(admin, known, only_new, mixed)

    # Before the pinned catalogue catches up: the unknown-only page has no
    # row, the mixed page misses the callout text, and the release says it
    # was read with the old catalogue.
    assert not BuilderPageText.objects.filter(
        document_key="page:only-new"
    ).exists()
    assert (
        BuilderPageText.objects.get(
            document_key="page:mixed", language_code="el"
        ).body
        == "Existing Item"
    )
    assert _read_with() == old_pinned.hash
    releases_before = BuilderRelease.objects.count()

    # After deploy, the PostSync hook (after_release) runs the command with
    # the refreshed pinned catalogue and repairs the rows with no publish,
    # queueing only the changed/new documents for Meilisearch. Keep only
    # this store row so the single-schema test database does not also run
    # the seeded webside tenant against the same tables.
    with schema_context("public"):
        Tenant.objects.exclude(pk=tenant.pk).exclude(
            schema_name="public"
        ).delete()

    online = {**settings.MEILISEARCH, "OFFLINE": False, "ASYNC_INDEXING": True}
    with (
        override_settings(MEILISEARCH=online),
        mock.patch(
            "builder.storefront.pinned_catalogue", return_value=new_pinned
        ),
        mock.patch("meili.tasks.index_documents_task.apply_async") as dispatch,
    ):
        call_command(
            "rebuild_page_text",
            all_tenants=True,
            stale=True,
            stdout=StringIO(),
            stderr=StringIO(),
        )

    assert BuilderRelease.objects.count() == releases_before
    only_new_row = BuilderPageText.objects.get(
        document_key="page:only-new", language_code="el"
    )
    mixed_row = BuilderPageText.objects.get(
        document_key="page:mixed", language_code="el"
    )
    known_row = BuilderPageText.objects.get(
        document_key="page:known", language_code="el"
    )
    assert only_new_row.body == "Fresh Callout"
    assert mixed_row.body == "Existing Item\nMixed Callout"
    assert known_row.body == "Steady Copy"
    assert _read_with() == new_pinned.hash

    expected_pks = sorted(
        BuilderPageText.objects.filter(
            document_key__in=["page:only-new", "page:mixed"]
        ).values_list("pk", flat=True)
    )
    assert dispatch.call_count == 1
    assert dispatch.call_args.kwargs["kwargs"] == {
        "app_label": "builder",
        "model_name": "builderpagetext",
        "pks": expected_pks,
    }


@override_settings(DEBUG=False)
def test_second_refresh_writes_nothing_and_takes_release_lock(
    admin, tenant, pinned_fake, features_on
):
    doc = _save(admin, "page:steady", "Steady Body")
    _publish(admin, doc)
    assert _read_with() == pinned_fake.hash

    online = {**settings.MEILISEARCH, "OFFLINE": False, "ASYNC_INDEXING": True}
    with (
        override_settings(MEILISEARCH=online),
        mock.patch("meili.tasks.index_documents_task.apply_async") as dispatch,
        CaptureQueriesContext(connection) as queries,
    ):
        rebuilt = page_text.rebuild_current(only_stale=True)

    assert rebuilt is False
    dispatch.assert_not_called()
    writes = [
        q["sql"]
        for q in queries.captured_queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes == []
    assert any(
        "pg_advisory_xact_lock" in q["sql"] for q in queries.captured_queries
    )


def test_one_store_failure_leaves_others_done_and_is_reported(
    admin, tenant, pinned_fake, features_on
):
    with schema_context("public"):
        Tenant.objects.exclude(pk=tenant.pk).exclude(
            schema_name="public"
        ).delete()
        failing = store_tenant("aaa_page_text_failing")
        succeeding = store_tenant("zzz_page_text_succeeding")
    doc = _save(admin, "page:shared", "Repaired Body")
    _publish(admin, doc)
    BuilderPageText.objects.update(body="Old Body")

    seen: list[str] = []

    def pinned_for(schema: str) -> storefront.Catalogue:
        seen.append(schema)
        if schema == failing.schema_name:
            raise RuntimeError("catalogue load exploded")
        return pinned_fake

    out, err = StringIO(), StringIO()
    with (
        mock.patch(
            "builder.storefront.pinned_catalogue", side_effect=pinned_for
        ),
        pytest.raises(CommandError, match=failing.schema_name) as exc_info,
    ):
        call_command(
            "rebuild_page_text", "--all-tenants", stdout=out, stderr=err
        )

    assert "catalogue load exploded" in str(exc_info.value)
    assert failing.schema_name in err.getvalue()
    assert succeeding.schema_name in seen
    assert (
        BuilderPageText.objects.get(
            document_key="page:shared", language_code="el"
        ).body
        == "Repaired Body"
    )


def test_database_error_on_live_store_is_reported_not_skipped(
    admin, tenant, pinned_fake, features_on
):
    with schema_context("public"):
        store = store_tenant("page_text_db_err")
    with (
        mock.patch(
            "builder.page_text.rebuild_current",
            side_effect=DatabaseError("lock timeout"),
        ),
        mock.patch(
            "builder.management.commands.rebuild_page_text."
            "tenant_utils.schema_exists",
            return_value=True,
        ),
        pytest.raises(CommandError, match=store.schema_name),
    ):
        call_command(
            "rebuild_page_text",
            "--tenant",
            store.schema_name,
            stdout=StringIO(),
            stderr=StringIO(),
        )


def test_rebuild_page_text_reaches_suspended_stores(
    admin, tenant, pinned_fake, features_on
):
    _publish(admin, _save(admin, "page:kept", "Body"))
    with schema_context("public"):
        active = store_tenant("page_text_active")
        suspended = store_tenant("page_text_suspended")
        with mock.patch("tenant.tasks.flush_tenant_media_task.apply_async"):
            assert suspend_tenant(suspended, reason=SuspendedReason.MANUAL)

    seen: list[str] = []

    def pinned_for(schema: str) -> storefront.Catalogue:
        seen.append(schema)
        return pinned_fake

    with mock.patch(
        "builder.storefront.pinned_catalogue", side_effect=pinned_for
    ):
        call_command(
            "rebuild_page_text",
            "--all-tenants",
            stdout=StringIO(),
            stderr=StringIO(),
        )

    assert {active.schema_name, suspended.schema_name} <= set(seen)


def test_a_store_whose_pages_say_nothing_is_read_once(
    admin, tenant, pinned_fake, features_on
):
    _publish(admin, _save(admin, "page:silent", ""))
    assert not BuilderPageText.objects.exists()
    BuilderRelease.objects.update(page_text_catalogue_hash="another")

    ran = [page_text.rebuild_current(only_stale=True) for _ in range(2)]

    assert ran == [True, False]


def test_a_release_of_an_older_image_is_read_again(
    admin, tenant, pinned_fake, features_on
):
    """It does not know the column, and may have read with its older list."""
    _publish(admin, _save(admin, "page:old", "Body"))
    BuilderRelease.objects.update(page_text_catalogue_hash="")

    assert page_text.rebuild_current(only_stale=True) is True
    assert _read_with() == pinned_fake.hash


def test_by_hand_the_texts_are_read_again_whatever_the_catalogue(
    admin, tenant, pinned_fake, features_on
):
    """A change to the code that reads them moves no catalogue."""
    _publish(admin, _save(admin, "page:hand", "Body"))
    BuilderPageText.objects.update(body="as read before")

    def body_after(**options) -> str:
        with mock.patch(
            "builder.management.commands.rebuild_page_text.Command"
            ".get_target_tenants",
            return_value=[None],
        ):
            call_command(
                "rebuild_page_text",
                tenant=tenant.schema_name,
                stdout=StringIO(),
                **options,
            )
        return BuilderPageText.objects.get(language_code="el").body

    assert body_after(stale=True) == "as read before"
    assert body_after() == "Body"


def test_reading_the_texts_again_moves_no_cache(
    admin, tenant, pinned_fake, features_on
):
    """What the release serves is as it was, so no store page is purged."""
    _publish(admin, _save(admin, "page:calm", "Body"))
    saved = mock.Mock()
    post_save.connect(saved, sender=BuilderRelease)
    try:
        page_text.rebuild_current(only_stale=False)
    finally:
        post_save.disconnect(saved, sender=BuilderRelease)

    saved.assert_not_called()
