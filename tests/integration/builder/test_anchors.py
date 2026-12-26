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

from builder import published, scheduling
from builder.block_upgrades import UPGRADES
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
from builder.storefront import clear_catalogue_cache, pinned_catalogue
from tenant.staff_actors import AGENT_CLIENT_ATTR
from tests.utils.builder import (
    catalogue_reads_at_release_locks,
    document,
    group_anchor_block,
    group_anchor_keys,
    reviewed_now,
    section,
)
from tests.utils.real_catalogues import payload as real_payload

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

    def test_a_restored_product_page_records_the_product_and_its_part(
        self, admin, catalogue, features_on
    ):
        """The product goes first, and holds a part of its own."""
        key = "template:product"
        old = save(admin, "one", 0, key=key)
        drafts.create_checkpoint(admin, key=key)
        real = real_payload("default")
        catalogue.blocks += [
            block
            for block in real["blocks"]
            if block["type"] in {"product_main", "element_group"}
        ]
        catalogue.template_defaults = {
            "product": real["templateDefaults"]["product"]
        }
        catalogue.templates_anchor_first = ["product"]
        catalogue.hash = "with-the-product"
        clear_catalogue_cache()

        restored = drafts.restore_version(
            admin, key=key, number=1, expected_revision=old.draft_revision
        )

        recorded = restored.versions.get(kind=VersionKind.RESTORE)
        assert recorded.data["order"] == ["product_main", "a"]
        assert recorded.block_types == [
            "banner@1",
            "element_group@1",
            "product_main@1",
        ]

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

    def test_a_storefront_that_does_not_say_where_it_goes_is_not_guessed_at(
        self, admin, catalogue, old
    ):
        """One from before ``templatesAnchorFirst``."""
        catalogue.templates_anchor_first = None
        catalogue.hash = "before-the-list"
        clear_catalogue_cache()
        before = stored().draft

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

        assert stored().draft == before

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


class TestAnAiWritesToTheOldPage:
    """The draft it replaces is frozen first, and lacks the anchor: that is no
    fault of the write, which holds it or gains it."""

    @pytest.fixture
    def app(self, admin, old):
        # A draft of the person's that no version holds yet.
        BuilderDocument.objects.filter(key=CONTACT).update(
            draft=document(("a", text("theirs")))
        )
        setattr(admin, AGENT_CLIENT_ATTR, "Claude")
        return admin

    @staticmethod
    def history() -> list[tuple[str, dict]]:
        return [
            (version.agent, version.data)
            for version in stored().versions.order_by("number")[2:]
        ]

    THEIRS = document(("a", text("theirs")), ("contact_form", FORM))

    def test_a_save_that_holds_it(self, app):
        saved = save(app, "new", 2, form=True)

        assert self.history() == [("", self.THEIRS), ("Claude", saved.draft)]
        assert saved.draft == document(("a", text("new")), ("form", FORM))

    def test_a_save_that_lacks_it_is_still_refused(self, app):
        with pytest.raises(DocumentInvalid) as refused:
            save(app, "new", 2)

        assert refusals(refused) == [(None, "/sections", "anchor_missing")]
        assert self.history() == []

    def test_a_restore(self, app):
        restored = drafts.restore_version(
            app, key=CONTACT, number=1, expected_revision=2
        )

        assert restored.draft == document(
            ("a", text("one")), ("contact_form", FORM)
        )
        assert self.history() == [
            ("", self.THEIRS),
            ("Claude", restored.draft),
        ]

    def test_a_discard(self, app):
        discarded = drafts.discard_draft(app, key=CONTACT, expected_revision=2)

        assert discarded.draft == document(
            ("a", text("two")), ("contact_form", FORM)
        )
        assert self.history() == [
            ("", self.THEIRS),
            ("Claude", discarded.draft),
        ]

    def test_a_change_a_person_keeps_from_the_editors_assistant(
        self, admin, old
    ):
        saved = drafts.save_draft(
            admin,
            key=CONTACT,
            draft=document(("a", text("new")), ("form", FORM)),
            i18n={},
            expected_revision=2,
            assistant=True,
        )

        before, kept = stored().versions.order_by("number")[2:]
        assert before.data == document(
            ("a", text("two")), ("contact_form", FORM)
        )
        assert (before.assistant, kept.assistant) == (False, True)
        assert kept.data == saved.draft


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


class TestAPageThatGainsItsAnchorInTheNextStorefront:
    """Django ships first: its pinned catalogue has the article as a post's
    anchor while the storefront that serves does not know it, nor sends
    ``templatesAnchorFirst``."""

    KEY = "template:blog-post"

    @pytest.fixture
    def post_page(self, admin, catalogue, features_on):
        """Published with a section and no article, by that storefront."""
        catalogue.templates.append("blog-post")
        catalogue.templates_anchor_first = None
        save(admin, "one", 0, key=self.KEY)
        publish(admin, self.KEY)
        return BuilderDocument.objects.get(key=self.KEY)

    def test_the_older_storefront_is_read_and_nothing_is_upgraded_by_it(
        self, admin, post_page, run
    ):
        assert self.KEY.partition(":")[2] in (
            pinned_catalogue("default").anchors
        )
        as_it_was = document(("a", text("one")))

        output = run("persist_block_upgrades")
        restored = drafts.restore_version(
            admin,
            key=self.KEY,
            number=1,
            expected_revision=post_page.draft_revision,
        )
        discarded = drafts.discard_draft(
            admin, key=self.KEY, expected_revision=restored.draft_revision
        )

        assert "upgraded 0 draft(s), 0 version(s): {}" in output
        assert (restored.draft, discarded.draft) == (as_it_was, as_it_was)
        assert [v.data for v in post_page.versions.all()] == [as_it_was]

    def test_the_newer_one_puts_the_article_above_the_section(
        self, catalogue, post_page, run
    ):
        catalogue.templates_anchor_first = ["blog-post"]
        catalogue.gain_anchor("article", "blog-post")

        output = run("persist_block_upgrades")

        assert "{'template:blog-post gained article@1': 2}" in output
        post_page.refresh_from_db()
        assert post_page.draft["order"] == ["article", "a"]
        assert [v.data["order"] for v in post_page.versions.all()] == [
            ["article", "a"]
        ]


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


class TestTheWayBackAfterTheAnchor:
    def test_a_restore_that_cannot_be_judged_is_one_line_of_the_report(
        self, catalogue, old, run
    ):
        report = run("persist_block_upgrades")
        run_id = report.rsplit("backup run ", 1)[1].split()[0]
        clear_catalogue_cache()
        catalogue.failure = requests.ConnectionError("down")

        with pytest.raises(CommandError) as refused:
            run("builder_rewrite_backups", "--restore", run_id)

        assert str(refused.value).endswith(
            "the storefront does not answer, so it cannot be checked that "
            "each page keeps its working part; nothing of this store restored"
        )
        assert stored().draft["order"] == ["a", "contact_form"]
        # The run's own release, and none of the restore.
        assert BuilderRelease.objects.count() == 3

    def test_an_older_run_is_judged_by_the_rows_it_would_put_back(
        self, admin, catalogue, features_on, run
    ):
        """The contact page was rewritten again since, to give it its anchor,
        so it is left; the rest of the older run is restored."""
        save(admin, "one", 0)
        save(admin, "about", 0, key="template:about")
        self.move_the_banner(catalogue, 2)
        with self.banner_step():
            older = run("persist_block_upgrades")
            run_id = older.rsplit("backup run ", 1)[1].split()[0]
            catalogue.gain_anchor("contact_form", "contact")
            run("persist_block_upgrades")

            with pytest.raises(CommandError) as left:
                run(
                    "builder_rewrite_backups",
                    "--restore",
                    run_id,
                    "--leave-changed-rows",
                )

        assert str(left.value).endswith(
            "template:contact draft: saved since the run; left as it is, the "
            "rest of the run restored"
        )
        assert stored().draft["order"] == ["a", "contact_form"]
        about = BuilderDocument.objects.get(key="template:about")
        assert about.draft["sections"]["a"]["type"] == "banner@1"

    @staticmethod
    def move_the_banner(catalogue, version: int) -> None:
        for block in catalogue.blocks:
            if block["type"] == "banner":
                block["version"] = version
        catalogue.hash = f"banner-{version}"
        clear_catalogue_cache()

    @staticmethod
    def banner_step():
        return mock.patch.dict(UPGRADES, {"banner": {1: dict}})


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


FOOTER_KEY = "group:footer"
FOOTER = section("store_footer@1")
COLUMNS = section("columns@1")


class TestTheFooter:
    """A section group with a working part: its document of today, the menu
    alone, is what the store goes on with; one without it gains it as a page
    does."""

    @pytest.fixture
    def footer(self, admin, catalogue, features_on):
        catalogue.gain_group_anchor()

        def store(*sections, revision=0):
            return drafts.save_draft(
                admin,
                key=FOOTER_KEY,
                draft=document(*sections),
                i18n={},
                expected_revision=revision,
            )

        return store

    def test_a_footer_is_published_with_the_stores_sections_around_it(
        self, admin, footer
    ):
        footer(("above", COLUMNS), ("menu", FOOTER), ("below", COLUMNS))

        publish(admin, FOOTER_KEY)

        groups = published.published_index("el")["groups"]
        assert groups["footer"]["order"] == ["above", "menu", "below"]

    def test_a_save_without_it_is_refused(self, footer):
        with pytest.raises(DocumentInvalid) as refused:
            footer(("above", COLUMNS))

        assert refusals(refused) == [(None, "/sections", "anchor_missing")]

    def test_the_stored_menu_alone_is_not_rewritten(self, admin, footer, run):
        footer(("menu", FOOTER))
        publish(admin, FOOTER_KEY)

        out = run("persist_block_upgrades")

        assert "upgraded 0 draft(s), 0 version(s): {}" in out
        assert BuilderDocument.objects.get(key=FOOTER_KEY).draft_revision == 1

    def test_one_saved_empty_gains_it_in_the_draft_and_the_version(
        self, admin, catalogue, features_on, run
    ):
        """What a store that took its menu out had saved: the storefront drew
        the standard links, and draws the same with the footer's own part."""
        catalogue.blocks.append(group_anchor_block("store_footer", "footer"))
        catalogue.hash = "the-block-alone"
        clear_catalogue_cache()
        drafts.save_draft(
            admin,
            key=FOOTER_KEY,
            draft=document(),
            i18n={},
            expected_revision=0,
        )
        publish(admin, FOOTER_KEY)
        catalogue.groups = group_anchor_keys("store_footer", "footer")
        catalogue.hash = "with-the-anchor"
        clear_catalogue_cache()

        dry = run("persist_block_upgrades", "--dry-run")
        out = run("persist_block_upgrades")

        gained = "{'group:footer gained store_footer@1': 2}"
        assert f"would upgrade 1 draft(s), 1 version(s): {gained}" in dry
        assert f"upgraded 1 draft(s), 1 version(s): {gained}" in out
        footer = BuilderDocument.objects.get(key=FOOTER_KEY)
        assert footer.draft == document(("store_footer", FOOTER))
        assert footer.versions.get().data == footer.draft
