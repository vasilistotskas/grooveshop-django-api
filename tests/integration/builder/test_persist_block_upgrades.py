"""``manage.py persist_block_upgrades``: what is stored moves to the current
version of its blocks, validated, and nothing a store can see changes."""

from __future__ import annotations

import contextlib
from io import StringIO
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from rest_framework.test import APIClient

from builder.models import (
    BuilderDocument,
    BuilderReference,
    BuilderRelease,
    BuilderRewriteBackup,
    BuilderRewriteRun,
    BuilderVersion,
)
from builder.services import drafts, publishing
from builder.storefront import clear_catalogue_cache
from tests.utils.block_upgrades import real_steps
from tests.utils.builder import TEXT, _schema, document, reviewed_now, section
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

HOME = "template:home"


def offers(version: int) -> dict:
    """The offers band at version 1, or at 2 with its data setting."""
    block = {
        "type": "offers_preview",
        "version": version,
        "accepts": [version],
        "translatable": ["/title"],
        "refs": {},
        "linkRefs": [],
        "limits": {},
        "children": {"allowed": []},
        "kinds": ["section"],
        "templates": ["home"],
    }
    if version == 1:
        return {
            **block,
            "schema": _schema(title=dict(TEXT), limit={"type": "integer"}),
        }
    return {
        **block,
        "upgrade": real_steps("offers_preview"),
        "schema": _schema(
            title=dict(TEXT),
            offers={
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
                "required": ["limit"],
                "additionalProperties": False,
            },
        ),
        "data": {
            "/offers": {
                "field": "query",
                "source": "promotion",
                "onEmpty": "hide",
                "maxLimit": 12,
            }
        },
    }


@pytest.fixture
def upgraded_catalogue(catalogue):
    """Moves the catalogue on from a store's stored documents, as a storefront
    release does."""

    def move():
        catalogue.blocks = [
            block
            for block in catalogue.blocks
            if block["type"] != "offers_preview"
        ] + [offers(2)]
        catalogue.data_limits = {
            "maxPickedIds": 24,
            "maxFilterIds": 5,
            "maxQueryLimit": 24,
            "maxQueriesPerDocument": 12,
        }
        catalogue.hash = "catalogue-hash-2"
        clear_catalogue_cache()

    catalogue.blocks.append(offers(1))
    return move


@pytest.fixture
def published(admin, catalogue, upgraded_catalogue, features_on):
    """A home page published at version 1 of its block."""
    draft = document(
        ("a", section("offers_preview@1", {"title": "Προσφορές", "limit": 4}))
    )
    drafts.save_draft(
        admin, key=HOME, draft=draft, i18n={}, expected_revision=0
    )
    publishing.publish(admin, keys=[HOME], reviewed=reviewed_now(HOME))
    upgraded_catalogue()
    return BuilderDocument.objects.get(key=HOME)


@pytest.fixture
def run(tenant):
    def go(*args, command="persist_block_upgrades"):
        out = StringIO()
        with mock.patch(
            "django_tenants.utils.tenant_context",
            lambda _tenant: contextlib.nullcontext(),
        ):
            call_command(
                command,
                "--tenant",
                tenant.schema_name,
                *args,
                stdout=out,
            )
        return out.getvalue()

    return go


def test_the_draft_and_the_version_move_and_the_version_keeps_its_number(
    published, run
):
    version = published.versions.get()
    revision = published.draft_revision

    report = run()

    published.refresh_from_db()
    after = BuilderVersion.objects.get(pk=version.pk)
    expected = {
        "type": "offers_preview@2",
        "settings": {"title": "Προσφορές", "offers": {"limit": 4}},
    }
    assert published.draft["sections"]["a"] == expected
    assert after.data["sections"]["a"] == expected
    assert after.number == version.number
    assert published.draft_revision == revision + 1
    assert "upgraded 1 draft(s), 1 version(s)" in report


def test_a_version_states_what_it_now_holds(published, run):
    version = published.versions.get()

    run()

    after = BuilderVersion.objects.get(pk=version.pk)
    assert after.block_types == ["offers_preview@2"]
    assert after.content_hash != version.content_hash
    assert after.catalogue_hash == "catalogue-hash-2"


def test_a_run_is_kept_and_can_be_put_back(published, run):
    version = published.versions.get()

    run_id = run().rsplit("backup run ", 1)[1].split()[0]
    kept = BuilderRewriteBackup.objects.filter(run__run=run_id).count()
    report = run("--restore", run_id, command="builder_rewrite_backups")

    after = BuilderVersion.objects.get(pk=version.pk)
    assert kept == 2
    assert "restored 1 draft(s), 1 version(s)" in report
    assert BuilderDocument.objects.get(key=HOME).draft == published.draft
    assert (after.data, after.block_types) == (
        version.data,
        ["offers_preview@1"],
    )
    assert after.content_hash == version.content_hash
    assert after.catalogue_hash == version.catalogue_hash
    assert not BuilderRewriteBackup.objects.exists()
    assert "upgraded 1 draft(s), 1 version(s)" in run()


@pytest.mark.parametrize("extra_args", [(), ("--dry-run",)])
def test_a_run_of_a_removed_command_is_refused_on_restore(
    tenant, published, run, extra_args
):
    run_id = run().rsplit("backup run ", 1)[1].split()[0]
    BuilderRewriteRun.objects.filter(run=run_id).update(
        command="migrate_builder_media"
    )
    published.refresh_from_db()
    draft_before = published.draft
    revision_before = published.draft_revision
    version_before = published.versions.get()

    with pytest.raises(CommandError) as exc_info:
        run(
            "--restore",
            run_id,
            *extra_args,
            command="builder_rewrite_backups",
        )

    assert str(exc_info.value) == (
        f"{tenant.schema_name}: run {run_id} was made by "
        "migrate_builder_media, which this release no longer has; its backups "
        f"hold a shape this release cannot read; --delete {run_id} removes it"
    )
    published.refresh_from_db()
    assert published.draft == draft_before
    assert published.draft_revision == revision_before
    assert (
        BuilderVersion.objects.get(pk=version_before.pk).content_hash
        == version_before.content_hash
    )
    assert BuilderRewriteBackup.objects.filter(run__run=run_id).count() == 2


def test_a_dry_run_keeps_nothing(published, run):
    report = run("--dry-run")

    assert "would upgrade 1 draft(s), 1 version(s)" in report
    assert "backup run" not in report
    assert not BuilderRewriteBackup.objects.exists()


def test_a_store_is_not_told_it_has_unpublished_changes(published, run):
    before = published.draft_revision

    run()

    published.refresh_from_db()
    assert (
        published.published_revision == published.draft_revision == before + 1
    )


def test_a_published_page_gets_the_dependency_rows_of_its_data(published, run):
    assert not BuilderReference.objects.filter(kind="queryPromotion").exists()

    run()

    assert BuilderReference.objects.filter(
        kind="queryPromotion", document=HOME
    ).exists()


def test_a_translation_moves_with_its_setting(
    admin, catalogue, upgraded_catalogue, features_on, run
):
    """The draft and the version both, and a language reads what it read:
    a setting renamed by an upgrade keeps its translation."""
    draft = document(
        ("a", section("offers_preview@1", {"title": "Προσφορές", "limit": 4}))
    )
    drafts.save_draft(
        admin,
        key=HOME,
        draft=draft,
        i18n={"en": {"a": {"/title": "Offers"}}},
        expected_revision=0,
    )
    publishing.publish(admin, keys=[HOME], reviewed=reviewed_now(HOME))
    upgraded_catalogue()
    current = offers(2)
    catalogue.blocks = [
        block for block in catalogue.blocks if block["type"] != "offers_preview"
    ] + [
        {
            **current,
            "version": 3,
            "accepts": [3],
            "translatable": ["/heading"],
            "schema": _schema(
                heading=dict(TEXT),
                offers=current["schema"]["properties"]["offers"],
            ),
        }
    ]
    catalogue.hash = "catalogue-hash-3"
    clear_catalogue_cache()

    run()

    stored = BuilderDocument.objects.get(key=HOME)
    version = stored.versions.get()
    moved = {"en": {"a": {"/heading": "Offers"}}}
    assert stored.draft_i18n == moved
    assert version.i18n == moved
    assert version.data["sections"]["a"]["settings"]["heading"] == "Προσφορές"
    assert publishing.check_publish(admin, keys=[HOME]).problems[0].code == (
        "nothing_to_publish"
    )


def test_the_upgraded_draft_is_the_upgraded_release(admin, published, run):
    run()

    check = publishing.check_publish(admin, keys=[HOME])

    assert [issue.code for issue in check.problems] == ["nothing_to_publish"]


def test_an_edit_of_the_upgraded_draft_publishes(admin, published, run):
    run()
    published.refresh_from_db()
    draft = published.draft
    draft["sections"]["a"]["settings"]["title"] = "Νέες προσφορές"
    drafts.save_draft(
        admin,
        key=HOME,
        draft=draft,
        i18n={},
        expected_revision=published.draft_revision,
    )

    assert publishing.check_publish(admin, keys=[HOME]).ok


def test_visitors_get_the_upgraded_page_at_once(published, run, tenant):
    """The public read is cached per release for up to a day."""

    def served():
        tenant.refresh_from_db()  # the cache generation, as each request does
        response = APIClient().get(
            reverse("builder:published", kwargs={"page_key": "home"}),
            {"locale": "el"},
        )
        assert response.status_code == 200
        body = response.json()
        return body["release"], body["page"]["sections"]["a"]["type"]

    assert served() == (1, "offers_preview@1")

    run("--dry-run")
    assert served() == (1, "offers_preview@1")

    run()
    assert served() == (2, "offers_preview@2")
    assert BuilderRelease.objects.get(number=2).versions == (
        BuilderRelease.objects.get(number=1).versions
    )

    run()
    assert served() == (2, "offers_preview@2")


def test_a_run_that_changed_only_old_versions_makes_no_release(
    admin, published, run
):
    """Upgrading a version the current release no longer holds does not cut
    a new release."""
    updated = document(
        (
            "a",
            section(
                "offers_preview@2",
                {"title": "Προσφορές", "offers": {"limit": 4}},
            ),
        )
    )
    drafts.save_draft(
        admin,
        key=HOME,
        draft=updated,
        i18n={},
        expected_revision=published.draft_revision,
    )
    publishing.publish(admin, keys=[HOME], reviewed=reviewed_now(HOME))
    assert BuilderRelease.objects.count() == 2

    report = run()

    assert "upgraded 0 draft(s), 1 version(s)" in report
    assert BuilderRelease.objects.count() == 2
    old_version = published.versions.get(number=1)
    assert old_version.data["sections"]["a"]["type"] == "offers_preview@2"


def test_the_release_note_is_in_greek(published, run):
    run_id = run().rsplit("backup run ", 1)[1].split()[0]

    assert (
        BuilderRelease.objects.get(number=2).note
        == "Τα αποθηκευμένα έγγραφα μεταφέρθηκαν στα τρέχοντα μπλοκ"
    )

    run("--restore", run_id, command="builder_rewrite_backups")
    assert (
        BuilderRelease.objects.get(number=3).note
        == "Αναιρέθηκε μια επανεγγραφή των αποθηκευμένων εγγράφων"
    )


def test_a_dry_run_writes_nothing(published, run):
    version = published.versions.get()

    report = run("--dry-run")

    published.refresh_from_db()
    after = BuilderVersion.objects.get(pk=version.pk)
    assert published.draft["sections"]["a"]["type"] == "offers_preview@1"
    assert after.content_hash == version.content_hash
    assert "would upgrade 1 draft(s), 1 version(s)" in report


def test_a_second_run_finds_nothing(published, run):
    run()
    version = published.versions.get()

    report = run()

    assert "upgraded 0 draft(s), 0 version(s): {}" in report
    after = BuilderVersion.objects.get(pk=version.pk)
    assert after.content_hash == version.content_hash


def test_a_feature_switched_off_does_not_stop_the_store(
    published, catalogue, run
):
    """Its block may still be on a page: the next publish refuses that, and
    the page must not stay on an old version until then."""
    gated = next(b for b in catalogue.blocks if b["type"] == "offers_preview")
    gated["feature"] = "newsletter"
    clear_catalogue_cache()

    switch_store_settings(NEWSLETTER_ENABLED=False)

    run()

    version = published.versions.get()
    assert version.data["sections"]["a"]["type"] == "offers_preview@2"


def test_a_feature_the_platform_does_not_know_stops_the_store(
    published, catalogue, run
):
    """A publish would refuse it, so the upgrade must not store it."""
    version = published.versions.get()
    gated = next(b for b in catalogue.blocks if b["type"] == "offers_preview")
    gated["feature"] = "no_such_feature"
    clear_catalogue_cache()

    with pytest.raises(CommandError, match="unknown_feature"):
        run()

    after = BuilderVersion.objects.get(pk=version.pk)
    assert after.data["sections"]["a"]["type"] == "offers_preview@1"


def test_one_document_that_fails_stops_the_store(published, run):
    """The version still upgrades cleanly; the draft does not, so neither is
    written."""
    version = published.versions.get()
    bad = document(("a", section("offers_preview@1", {"nonsense": True})))
    BuilderDocument.objects.filter(pk=published.pk).update(draft=bad)

    with pytest.raises(CommandError, match=rf"{HOME} draft"):
        run()

    after = BuilderVersion.objects.get(pk=version.pk)
    assert after.content_hash == version.content_hash
    assert after.data["sections"]["a"]["type"] == "offers_preview@1"


def test_a_step_this_release_does_not_know_stops_the_store(
    published, catalogue, run
):
    """The storefront is ahead: nothing is written, and a release that knows
    the step runs it."""
    draft, version = published.draft, published.versions.get()
    band = next(b for b in catalogue.blocks if b["type"] == "offers_preview")
    band["upgrade"] = {"1": [{"do": "split", "at": "/limit"}]}
    clear_catalogue_cache()

    with pytest.raises(CommandError, match="upgrade step 'split'"):
        run()

    published.refresh_from_db()
    assert published.draft == draft
    after = BuilderVersion.objects.get(pk=version.pk)
    assert after.content_hash == version.content_hash
