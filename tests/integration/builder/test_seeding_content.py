"""``builder.seeding.seed_with_content``: content released in one release
over a store with nothing, or with only the untouched defaults, validated
like a publish, and never over anything an editor did."""

from __future__ import annotations

import threading

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from builder import seeding
from builder.errors import DocumentInvalid
from builder.models import BuilderDocument, BuilderReference, BuilderRelease
from builder.services import drafts
from product.factories.product import ProductFactory
from tests.utils.builder import document, hero, section
from tests.utils.sql_locks import (
    document_lock_statements,
    first_lock_position,
    in_key_order,
)
from tests.utils.staff import bind_store_tenant

HOME = "template:home"
ABOUT = "page:our-story"
NOTE = "Demo content"


def _seed(key: str, data: dict, i18n: dict | None = None) -> seeding.Seed:
    return seeding.Seed(key=key, data=data, i18n=i18n or {})


def _about() -> seeding.Seed:
    # ``columns`` names no template, so a page takes it; ``hero`` is home's.
    return _seed(ABOUT, document(("c", section("columns@1"))))


@pytest.mark.django_db
class TestAcceptsContent:
    def test_an_empty_store_accepts_content(self):
        assert seeding.accepts_content() is True

    def test_untouched_defaults_accept_content(self):
        assert seeding.seed_store() is not None

        assert seeding.accepts_content() is True

    def test_a_saved_draft_refuses_content(
        self, tenant, catalogue, features_on, admin
    ):
        seeding.seed_store()
        drafts.save_draft(
            admin,
            key=HOME,
            draft=document(("a", hero(title="Mine"))),
            i18n={},
            expected_revision=1,
        )

        assert seeding.accepts_content() is False

    def test_a_store_with_only_a_draft_refuses_content(
        self, tenant, catalogue, features_on, admin
    ):
        drafts.save_draft(
            admin,
            key=HOME,
            draft=document(("a", hero())),
            i18n={},
            expected_revision=0,
        )

        assert seeding.accepts_content() is False


@pytest.mark.django_db
class TestSeedWithContent:
    def test_an_empty_store_gets_one_release_of_the_content(
        self, tenant, catalogue, features_on
    ):
        data = document(("a", hero()))

        release = seeding.seed_with_content([_seed(HOME, data)], note=NOTE)

        assert release is not None
        assert release.number == 1
        assert release.note == NOTE
        assert release.published_by_staff_id is None
        assert set(release.versions) == {HOME}
        home = BuilderDocument.objects.get(key=HOME)
        assert home.draft == data
        assert home.draft_revision == home.published_revision == 1

    def test_untouched_defaults_are_replaced_where_named_and_kept_elsewhere(
        self, tenant, catalogue, features_on
    ):
        defaults = seeding.seed_store()
        assert defaults is not None

        release = seeding.seed_with_content([_about()], note=NOTE)

        assert release is not None
        assert release.number == 2
        assert release.versions[HOME] == defaults.versions[HOME]
        assert set(release.versions) == {HOME, ABOUT}

    def test_a_named_default_gets_a_new_version_and_revision(
        self, tenant, catalogue, features_on
    ):
        defaults = seeding.seed_store()
        assert defaults is not None

        release = seeding.seed_with_content(
            [_seed(HOME, document(("a", hero())))], note=NOTE
        )

        assert release is not None
        assert release.versions[HOME] != defaults.versions[HOME]
        home = BuilderDocument.objects.get(key=HOME)
        assert home.draft_revision == home.published_revision == 2
        assert home.versions.count() == 2

    def test_a_store_an_editor_touched_is_left_alone(
        self, tenant, catalogue, features_on, admin
    ):
        seeding.seed_store()
        drafts.save_draft(
            admin,
            key=HOME,
            draft=document(("a", hero(title="Mine"))),
            i18n={},
            expected_revision=1,
        )

        assert seeding.seed_with_content([_about()], note=NOTE) is None

        assert BuilderRelease.objects.count() == 1
        assert not BuilderDocument.objects.filter(key=ABOUT).exists()

    def test_a_store_with_only_a_draft_is_left_alone(
        self, tenant, catalogue, features_on, admin
    ):
        drafts.save_draft(
            admin,
            key=HOME,
            draft=document(("a", hero())),
            i18n={},
            expected_revision=0,
        )

        assert seeding.seed_with_content([_about()], note=NOTE) is None
        assert not BuilderRelease.objects.exists()

    def test_invalid_content_writes_nothing(
        self, tenant, catalogue, features_on
    ):
        with pytest.raises(DocumentInvalid) as caught:
            seeding.seed_with_content(
                [_about(), _seed(HOME, document(("a", section("nope@1"))))],
                note=NOTE,
            )

        assert {issue.document for issue in caught.value.issues} == {HOME}
        assert not BuilderDocument.objects.exists()
        assert not BuilderRelease.objects.exists()

    def test_a_reference_to_nothing_writes_nothing(
        self, tenant, catalogue, features_on
    ):
        with pytest.raises(DocumentInvalid) as caught:
            seeding.seed_with_content(
                [_seed(HOME, document(("a", hero(productId=987654))))],
                note=NOTE,
            )

        assert [issue.code for issue in caught.value.issues] == [
            "reference_not_found"
        ]
        assert not BuilderDocument.objects.exists()
        assert not BuilderRelease.objects.exists()

    def test_references_are_indexed_like_a_publishs(
        self, tenant, catalogue, features_on
    ):
        product = ProductFactory(active=True)

        seeding.seed_with_content(
            [_seed(HOME, document(("a", hero(productId=product.pk))))],
            note=NOTE,
        )

        assert BuilderReference.objects.filter(
            kind="product", target=str(product.pk)
        ).exists()

    def test_a_seed_may_point_at_another_seed(
        self, tenant, catalogue, features_on
    ):
        release = seeding.seed_with_content(
            [
                _seed(HOME, document(("a", hero(pageSlug="our-story")))),
                _about(),
            ],
            note=NOTE,
        )

        assert release is not None
        assert set(release.versions) == {HOME, ABOUT}


@pytest.mark.django_db
def test_it_holds_every_document_before_it_checks_the_store(
    tenant, catalogue, features_on
):
    """The untouched check reads every document, so every document row is
    held, in key order, before that check runs."""
    seeding.seed_store()

    with CaptureQueriesContext(connection) as queries:
        assert seeding.seed_with_content([_about()], note=NOTE) is not None

    locks = document_lock_statements(queries.captured_queries)
    assert locks
    assert all(in_key_order(sql) for sql in locks), locks
    first_release_read = next(
        position
        for position, query in enumerate(queries.captured_queries)
        if 'FROM "builder_builderrelease"' in query["sql"]
    )
    held_at = first_lock_position(
        queries.captured_queries, "builder_builderdocument"
    )
    assert held_at is not None
    assert held_at < first_release_read


@pytest.mark.django_db(transaction=True)
def test_an_editors_save_in_flight_is_never_overwritten(
    tenant, catalogue, features_on, admin
):
    """Real commits on real connections: an editor's save holds the home
    document while the seed runs. The seed waits for it, then finds a
    touched store and writes nothing; the editor's draft stays. Each thread
    has its own connection, so each binds the store, as a request would."""
    seeding.seed_store()
    saved = threading.Event()
    commit = threading.Event()
    outcome: dict[str, object] = {}

    def editor() -> None:
        bind_store_tenant(tenant)
        try:
            with transaction.atomic():
                drafts.save_draft(
                    admin,
                    key=HOME,
                    draft=document(("a", hero(title="Mine"))),
                    i18n={},
                    expected_revision=1,
                )
                saved.set()
                commit.wait(timeout=10)
        finally:
            connection.close()

    def seed() -> None:
        bind_store_tenant(tenant)
        try:
            outcome["release"] = seeding.seed_with_content(
                [_seed(HOME, document(("a", hero(title="Seeded"))))], note=NOTE
            )
        finally:
            connection.close()

    editing = threading.Thread(target=editor)
    editing.start()
    assert saved.wait(timeout=10)
    seeding_thread = threading.Thread(target=seed)
    seeding_thread.start()
    seeding_thread.join(timeout=1)
    assert seeding_thread.is_alive(), "the seed did not wait for the editor"
    commit.set()
    editing.join(timeout=10)
    seeding_thread.join(timeout=10)

    assert outcome["release"] is None
    home = BuilderDocument.objects.get(key=HOME)
    assert home.draft == document(("a", hero(title="Mine")))
    assert BuilderRelease.objects.count() == 1
