"""No path stores or publishes a page without its working part.

Every version was valid when it was made, so nothing validates a stored one
again; a page saved before it had an anchor is the one that would slip
through. Each test here starts from such a page: the storefront's release
gives the contact page its anchor after the store saved it.
"""

from __future__ import annotations

import contextlib
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from builder import scheduling
from builder.errors import DocumentInvalid, StorefrontUnavailableError
from builder.models import (
    BuilderDocument,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
    ScheduleStatus,
    VersionKind,
)
from builder.services import drafts, publishing
from builder.storefront import clear_catalogue_cache
from tenant.staff_actors import AGENT_CLIENT_ATTR
from tests.utils.builder import (
    catalogue_reads_at_release_locks,
    document,
    reviewed_now,
    section,
)

pytestmark = pytest.mark.django_db

CONTACT = "template:contact"
FORM = section("contact_form@1")


def text(words: str) -> dict:
    return section("banner@1", {"text": words})


def save(admin, words: str, revision: int, *, key: str = CONTACT, form=False):
    sections = [("a", text(words)), *([("form", FORM)] if form else [])]
    return drafts.save_draft(
        admin,
        key=key,
        draft=document(*sections),
        i18n={},
        expected_revision=revision,
    )


def publish(admin, key: str = CONTACT) -> BuilderRelease:
    return publishing.publish(
        admin, keys=[key], reviewed=reviewed_now(key)
    ).release


def stored() -> BuilderDocument:
    return BuilderDocument.objects.get(key=CONTACT)


def refusals(error) -> list[tuple[str | None, str, str]]:
    return [(i.document, i.path, i.code) for i in error.value.issues]


MISSING = [(CONTACT, "/sections", "anchor_missing")]


@pytest.fixture
def old(admin, catalogue, features_on):
    """Versions 1 and 2 of the contact page, both released (releases 1 and
    2), before the storefront gave the page its anchor."""
    save(admin, "one", 0)
    publish(admin)
    save(admin, "two", 1)
    publish(admin)
    catalogue.gain_anchor("contact_form", "contact")
    return stored()


@pytest.fixture
def run(tenant):
    def go(command, *args):
        out = StringIO()
        with mock.patch(
            "core.management.tenant_mixin.tenant_utils.tenant_context",
            lambda _tenant: contextlib.nullcontext(),
        ):
            call_command(
                command, *args, "--tenant", tenant.schema_name, stdout=out
            )
        return out.getvalue()

    return go


class TestDrafts:
    def test_a_save_and_a_publish_of_the_old_page_are_refused(self, admin, old):
        with pytest.raises(DocumentInvalid) as saved:
            save(admin, "three", old.draft_revision)
        with pytest.raises(DocumentInvalid) as released:
            publish(admin)

        assert refusals(saved) == [(None, "/sections", "anchor_missing")]
        assert refusals(released) == MISSING

    def test_a_restored_version_gains_it(self, admin, old):
        restored = drafts.restore_version(
            admin, key=CONTACT, number=1, expected_revision=old.draft_revision
        )

        assert restored.draft == document(
            ("a", text("one")), ("contact_form", FORM)
        )
        recorded = restored.versions.get(number=3)
        first = restored.versions.get(number=1)
        assert recorded.kind == VersionKind.RESTORE
        assert recorded.restored_from == 1
        assert recorded.data == restored.draft
        assert recorded.block_types == ["banner@1", "contact_form@1"]
        assert recorded.content_hash != first.content_hash
        assert recorded.size_bytes > first.size_bytes
        # What it records is what a publish of the same draft derives.
        publish(admin)
        assert restored.versions.count() == 3
        assert first.data == document(("a", text("one")))

    def test_a_discarded_draft_gains_it_and_is_not_the_published_one(
        self, admin, old
    ):
        discarded = drafts.discard_draft(
            admin, key=CONTACT, expected_revision=old.draft_revision
        )

        assert discarded.draft == document(
            ("a", text("two")), ("contact_form", FORM)
        )
        assert discarded.published_revision is None
        publish(admin)
        assert stored().published_revision == discarded.draft_revision

    @pytest.mark.parametrize("app", [False, True])
    def test_a_page_never_published_is_discarded_to_its_anchor(
        self, admin, catalogue, features_on, app
    ):
        catalogue.gain_anchor("contact_form", "contact")
        save(admin, "one", 0, form=True)
        if app:
            setattr(admin, AGENT_CLIENT_ATTR, "Claude")

        discarded = drafts.discard_draft(
            admin, key=CONTACT, expected_revision=1
        )

        assert discarded.draft == document(("contact_form", FORM))
        assert discarded.published_revision is None

    def test_a_page_that_holds_it_asks_the_storefront_nothing(
        self, admin, catalogue, features_on
    ):
        catalogue.gain_anchor("contact_form", "contact")
        save(admin, "one", 0, form=True)
        first = publish(admin)
        save(admin, "two", 1, form=True)
        publish(admin)
        clear_catalogue_cache()
        catalogue.failure = requests.ConnectionError("down")

        drafts.restore_version(
            admin, key=CONTACT, number=1, expected_revision=2
        )
        discarded = drafts.discard_draft(
            admin, key=CONTACT, expected_revision=3
        )
        publishing.rollback(admin, release_id=first.pk)
        publishing.publish_version(admin, key=CONTACT, number=2)

        assert discarded.published_revision == discarded.draft_revision

    def test_nothing_is_stored_when_the_storefront_cannot_say(
        self, admin, catalogue, old
    ):
        catalogue.failure = requests.ConnectionError("down")

        with pytest.raises(StorefrontUnavailableError):
            drafts.restore_version(
                admin,
                key=CONTACT,
                number=1,
                expected_revision=old.draft_revision,
            )
        with pytest.raises(StorefrontUnavailableError):
            drafts.discard_draft(
                admin, key=CONTACT, expected_revision=old.draft_revision
            )

        assert stored().draft == old.draft
        assert stored().draft_revision == old.draft_revision


class TestReleases:
    def test_a_version_without_it_is_not_released(self, admin, old):
        with pytest.raises(DocumentInvalid) as refused:
            publishing.publish_version(admin, key=CONTACT, number=1)

        assert refusals(refused) == MISSING
        assert BuilderRelease.objects.count() == 2

    def test_a_rollback_to_one_is_refused(self, admin, old):
        first = BuilderRelease.objects.get(number=1)

        with pytest.raises(DocumentInvalid) as refused:
            publishing.rollback(admin, release_id=first.pk)

        assert refusals(refused) == MISSING
        assert BuilderRelease.objects.count() == 2

    def test_a_rollback_that_leaves_the_page_as_it_is_goes_through(
        self, admin, catalogue, features_on
    ):
        """The page shown does not change, so the way back of every other
        page stays open until the stored pages are upgraded, with no word
        from the storefront."""
        save(admin, "one", 0)
        publish(admin)
        save(admin, "about one", 0, key="template:about")
        target = publish(admin, "template:about")
        save(admin, "about two", 1, key="template:about")
        publish(admin, "template:about")
        catalogue.gain_anchor("contact_form", "contact")
        catalogue.failure = requests.ConnectionError("down")

        rolled = publishing.rollback(admin, release_id=target.pk)

        assert rolled.versions == target.versions

    def test_the_storefront_is_asked_before_the_release_lock(
        self, admin, catalogue, old
    ):
        first = BuilderRelease.objects.get(number=1)
        clear_catalogue_cache()
        before = len(catalogue.calls)

        with (
            catalogue_reads_at_release_locks(catalogue) as seen,
            pytest.raises(DocumentInvalid),
        ):
            publishing.rollback(admin, release_id=first.pk)

        assert seen == [before + 1]

    def test_an_older_storefront_keeps_every_way_back(
        self, admin, catalogue, features_on
    ):
        """This release live before the storefront that has the anchor."""
        save(admin, "one", 0)
        first = publish(admin)
        save(admin, "two", 1)
        publish(admin)

        publishing.publish_version(admin, key=CONTACT, number=1)
        publishing.publish_version(admin, key=CONTACT, number=2)
        rolled = publishing.rollback(admin, release_id=first.pk)
        restored = drafts.restore_version(
            admin, key=CONTACT, number=1, expected_revision=2
        )

        assert rolled.versions == first.versions
        assert restored.draft == document(("a", text("one")))


class TestSchedules:
    @pytest.fixture
    def waiting(self, admin, catalogue, features_on):
        save(admin, "one", 0)
        schedule = scheduling.schedule_publish(
            admin,
            keys=[CONTACT],
            when=timezone.now() + timedelta(hours=1),
            reviewed=reviewed_now(CONTACT),
        )
        BuilderScheduledPublish.objects.filter(pk=schedule.pk).update(
            scheduled_for=timezone.now() - timedelta(minutes=1)
        )
        catalogue.gain_anchor("contact_form", "contact")
        return schedule

    def test_a_page_frozen_without_it_fails_and_says_why(self, waiting):
        assert scheduling.run_due() == {"due": 1, "published": 0}

        waiting.refresh_from_db()
        assert waiting.status == ScheduleStatus.FAILED
        assert [
            (p["document"], p["code"], p["params"]) for p in waiting.failure
        ] == [
            (
                CONTACT,
                "anchor_missing",
                {"type": "contact_form", "template": "contact"},
            )
        ]
        assert not BuilderRelease.objects.exists()

    def test_it_waits_while_the_storefront_does_not_answer(
        self, catalogue, waiting
    ):
        catalogue.failure = requests.ConnectionError("down")

        assert scheduling.run_due() == {"due": 1, "published": 0}

        waiting.refresh_from_db()
        assert waiting.status == ScheduleStatus.PENDING

    def test_the_stored_upgrade_reaches_it(self, waiting, run):
        run("persist_block_upgrades")

        assert scheduling.run_due() == {"due": 1, "published": 1}
        (released,) = BuilderRelease.objects.get().versions.values()
        data = BuilderVersion.objects.get(pk=released).data
        assert data["order"] == ["a", "contact_form"]


class TestTheStoredUpgrade:
    def test_a_dry_run_names_the_page_that_gains_it_and_writes_nothing(
        self, admin, old, run
    ):
        report = run("persist_block_upgrades", "--dry-run")

        assert (
            "would upgrade 1 draft(s), 2 version(s): "
            "{'template:contact gained contact_form@1': 3}"
        ) in report
        assert stored().draft == old.draft

    def test_the_page_can_be_published_after_it(self, admin, old, run):
        run("persist_block_upgrades")
        document_ = stored()
        assert document_.draft["order"] == ["a", "contact_form"]
        assert document_.published_revision == document_.draft_revision
        assert [v.data["order"] for v in document_.versions.all()] == [
            ["a", "contact_form"],
            ["a", "contact_form"],
        ]

        saved = drafts.save_draft(
            admin,
            key=CONTACT,
            draft=document(
                ("a", text("three")),
                ("contact_form", FORM),
            ),
            i18n={},
            expected_revision=document_.draft_revision,
        )
        publish(admin)
        first = BuilderRelease.objects.get(number=1)
        publishing.rollback(admin, release_id=first.pk)

        assert saved.draft["order"] == ["a", "contact_form"]
        assert "upgraded 0 draft(s), 0 version(s)" in run(
            "persist_block_upgrades"
        )

    def test_the_run_goes_back_only_under_the_older_storefront(
        self, catalogue, old, run
    ):
        report = run("persist_block_upgrades")
        run_id = report.rsplit("backup run ", 1)[1].split()[0]

        with pytest.raises(CommandError, match=CONTACT) as refused:
            run("builder_rewrite_backups", "--restore", run_id)
        assert "put the older storefront back first" in str(refused.value)
        assert stored().draft["order"] == ["a", "contact_form"]

        catalogue.blocks.pop()
        catalogue.template_defaults = None
        catalogue.hash = "the-older-storefront"
        clear_catalogue_cache()
        report = run("builder_rewrite_backups", "--restore", run_id)

        assert "restored 1 draft(s), 2 version(s)" in report
        assert stored().draft == old.draft


class TestThePagesANewPageTypeWouldTake:
    def test_lists_a_draft_a_published_and_a_deleted_page(
        self, admin, catalogue, features_on, run
    ):
        for slug in ("basket", "offers-now", "gone", "other"):
            save(admin, slug, 0, key=f"page:{slug}")
        publish(admin, "page:offers-now")
        BuilderDocument.objects.get(key="page:gone").delete()
        before = list(BuilderDocument.objects.all_with_deleted().values())

        report = run(
            "builder_page_keys_taken", "basket", "offers-now", "gone", "new"
        )

        assert report.splitlines()[-3:] == [
            "page:basket (draft)",
            "page:gone (deleted)",
            "page:offers-now (published)",
        ]
        after = list(BuilderDocument.objects.all_with_deleted().values())
        assert after == before

    def test_says_none_and_refuses_what_is_no_key(self, tenant, run):
        assert run("builder_page_keys_taken", "cart").splitlines()[-1] == "none"
        with pytest.raises(CommandError, match="page:Not A Key"):
            run("builder_page_keys_taken", "Not A Key")
