"""``builder.0021``: two page types of the storefront become the store's pages.

What must hold: the key moves everywhere it is stored, the current release and
the older ones included, so the page is served, edited, rolled back and deleted
under one key; every other document stays as it is.
"""

from __future__ import annotations

import importlib
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection
from django.utils import timezone

from builder import published
from builder.models import (
    BuilderDocument,
    BuilderPreviewLink,
    BuilderReference,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
)
from forms.factories import FormAnswerFactory
from tests.utils.builder import document, section

pytestmark = pytest.mark.django_db

OLD = "template:what-is-microlearning"
NEW = "page:what-is-microlearning"
HOME = "template:home"


def rename() -> None:
    module = importlib.import_module(
        "builder.migrations.0021_two_templates_become_the_stores_pages"
    )
    module.rename(apps, SimpleNamespace(connection=connection))


def stored(key: str) -> BuilderVersion:
    kind = key.partition(":")[0]
    draft = document(("a", section("banner@1", {"text": key})))
    page = BuilderDocument.objects.create(key=key, kind=kind, draft=draft)
    return BuilderVersion.objects.create(
        document=page,
        number=1,
        data=draft,
        catalogue_hash="h",
        content_hash=key,
        size_bytes=1,
    )


@pytest.fixture
def store(tenant):
    page, home = stored(OLD), stored(HOME)
    versions = {OLD: page.pk, HOME: home.pk}
    BuilderRelease.objects.create(number=1, versions={OLD: page.pk})
    BuilderRelease.objects.create(number=2, versions=versions)
    BuilderScheduledPublish.objects.create(
        scheduled_for=timezone.now() + timedelta(days=1),
        versions=versions,
        revisions={OLD: 3, HOME: 4},
    )
    BuilderPreviewLink.objects.create(
        token_hash="t",
        snapshots={OLD: {"data": {}, "i18n": {}}},
        expires_at=timezone.now() + timedelta(days=1),
    )
    BuilderReference.objects.create(
        kind="product", target="7", document=OLD, node_path="/a"
    )
    FormAnswerFactory(document_key=OLD)
    return page, home


def test_the_key_moves_everywhere_it_is_stored(store):
    page, home = store

    rename()

    moved = BuilderDocument.objects.get(pk=page.document_id)
    assert (moved.key, moved.kind) == (NEW, "page")
    assert BuilderDocument.objects.get(pk=home.document_id).key == HOME
    assert dict(BuilderRelease.objects.values_list("number", "versions")) == {
        1: {NEW: page.pk},
        2: {HOME: home.pk, NEW: page.pk},
    }
    waiting = BuilderScheduledPublish.objects.get()
    assert waiting.versions == {HOME: home.pk, NEW: page.pk}
    assert waiting.revisions == {HOME: 4, NEW: 3}
    assert set(BuilderPreviewLink.objects.get().snapshots) == {NEW}
    assert BuilderReference.objects.get().document == NEW
    assert apps.get_model("forms", "FormAnswer").objects.get().document_key == (
        NEW
    )


def test_a_visitor_gets_the_same_page_before_and_after(store):
    def served():
        key = published._page_document_key(
            BuilderRelease.objects.get(number=2).versions,
            "what-is-microlearning",
        )
        return key, BuilderVersion.objects.get(document__key=key).data

    before = served()
    rename()
    after = served()

    assert (before[0], after[0]) == (OLD, NEW)
    assert before[1] == after[1]


def test_a_page_the_store_already_has_under_the_name_is_left_alone(store):
    own = stored(NEW)

    rename()

    assert set(BuilderDocument.objects.values_list("key", flat=True)) == {
        OLD,
        NEW,
        HOME,
    }
    assert BuilderVersion.objects.get(document__key=NEW).pk == own.pk
