"""Which documents name a product or a category: released, waiting for their
time, or a draft."""

from __future__ import annotations

from typing import Any
from unittest import mock

import pytest
import requests
from django.db import connection, transaction
from django.db.models import F
from django.utils import translation

from builder.factories import (
    BuilderDocumentFactory,
    BuilderReferenceFactory,
    BuilderScheduledPublishFactory,
    BuilderVersionFactory,
)
from builder.models import BuilderDocument, ReferenceKind
from builder.uses import DocumentUses, DraftsUnread, hold_documents
from tests.utils.builder import document, hero, section
from tests.utils.concurrency import in_thread

pytestmark = pytest.mark.django_db

PRODUCT, CATEGORY = ReferenceKind.PRODUCT, ReferenceKind.CATEGORY


@pytest.fixture(autouse=True)
def store(catalogue, tenant):
    with translation.override("en"):
        yield catalogue


def draft(key: str, *blocks: dict[str, Any], **fields: Any) -> BuilderDocument:
    return BuilderDocumentFactory(
        key=key,
        draft=document(*((f"s{n}", each) for n, each in enumerate(blocks))),
        **fields,
    )


def test_the_current_release(store):
    BuilderReferenceFactory(kind=PRODUCT, target="7", document="template:home")
    BuilderReferenceFactory(kind=PRODUCT, target="7", document="page:offers")
    BuilderReferenceFactory(kind=CATEGORY, target="8", document="page:offers")

    found = DocumentUses().of(PRODUCT, [7, 8])

    assert found == {7: "Page: offers, Template: home"}
    assert store.calls == []


@pytest.mark.parametrize(
    "block",
    [
        hero(productId=7),
        hero(link={"ref": {"kind": "product", "id": 7}}),
        hero(cards=[{}, {"link": {"ref": {"kind": "product", "id": 7}}}]),
        section("hero@2", {"title": "x"}, blocks={"b": hero(productId=7)}),
    ],
)
def test_a_draft(block):
    draft("page:offers", hero(), block)

    uses = DocumentUses()

    assert uses.of(PRODUCT, [7, 8]) == {7: "Page: offers (not published)"}
    assert uses.of(CATEGORY, [7, 8]) == {}


def test_a_list_of_a_draft(store):
    """Hand-picked products, and the category a list is of."""
    store.data_limits = {
        "maxQueriesPerDocument": 12,
        "maxQueryLimit": 24,
        "maxPickedIds": 24,
        "maxFilterIds": 10,
    }
    [grid] = [each for each in store.blocks if each["type"] == "banner"]
    grid["schema"]["properties"]["products"] = {"type": "object"}
    grid["data"] = {
        "/products": {
            "field": "query",
            "source": "product",
            "onEmpty": "hide",
            "maxLimit": 24,
        }
    }
    draft(
        "page:offers",
        section("banner@1", {"products": {"mode": "picked", "ids": [6, 7]}}),
        section(
            "banner@1",
            {
                "products": {
                    "mode": "filter",
                    "categories": [8],
                    "ordering": "newest",
                    "limit": 9,
                }
            },
        ),
    )

    uses = DocumentUses()

    assert set(uses.of(PRODUCT, [6, 7, 8, 9])) == {6, 7}
    assert set(uses.of(CATEGORY, [6, 7, 8, 9])) == {8}


@pytest.mark.parametrize("type_", ["gone@1", "hero@1"])
def test_a_block_the_catalogue_does_not_have_may_name_anything(type_):
    draft("page:offers", section(type_, {"deep": [{"some": 7}]}))

    uses = DocumentUses()

    assert set(uses.of(PRODUCT, [7, 8])) == {7}
    assert set(uses.of(CATEGORY, [7, 8])) == {7}


def test_a_draft_that_is_released_as_it_is_is_not_read(store):
    draft("page:offers", hero(productId=7))
    BuilderDocument.objects.update(published_revision=F("draft_revision"))

    assert DocumentUses().of(PRODUCT, [7]) == {}
    assert store.calls == []


def test_a_document_that_has_it_live_too_is_named_once():
    draft("page:offers", hero(productId=7))
    BuilderReferenceFactory(kind=PRODUCT, target="7", document="page:offers")

    assert DocumentUses().of(PRODUCT, [7]) == {7: "Page: offers"}


def test_a_draft_is_read_again_once_it_is_saved():
    offers = draft("page:offers", hero())
    uses = DocumentUses()
    uses.prepare()
    assert uses.of(PRODUCT, [7]) == {}

    offers.draft = document(("s0", hero(productId=7)))
    offers.draft_revision += 1
    offers.save()

    assert uses.of(PRODUCT, [7]) == {7: "Page: offers (not published)"}


@pytest.mark.parametrize(
    ("status", "found"),
    [("pending", {7: "Page: offers (scheduled)"}), ("cancelled", {})],
)
def test_what_waits_for_its_time(status, found):
    offers = BuilderDocumentFactory(
        key="page:offers", published_revision=1, draft_revision=1
    )
    version = BuilderVersionFactory(
        document=offers, refs={"product": {"7": ["/sections/a"]}}
    )
    BuilderScheduledPublishFactory(
        versions={"page:offers": version.pk}, status=status
    )

    assert DocumentUses().of(PRODUCT, [7]) == found


def test_drafts_that_cannot_be_read_are_not_taken_for_empty(store):
    draft("page:offers", hero())
    store.failure = requests.ConnectionError("down")

    with pytest.raises(DraftsUnread):
        DocumentUses().of(PRODUCT, [7])


def test_a_draft_that_is_published_while_it_is_asked_about():
    """It leaves the drafts as it joins the release: found in one of them."""
    offers = draft("page:offers", hero(productId=7))
    uses = DocumentUses()
    real = uses._scheduled

    def published_meanwhile():
        BuilderReferenceFactory(
            kind=PRODUCT, target="7", document="page:offers"
        )
        BuilderDocument.objects.filter(pk=offers.pk).update(
            published_revision=F("draft_revision")
        )
        return real()

    with mock.patch.object(uses, "_scheduled", published_meanwhile):
        assert uses.of(PRODUCT, [7]) == {7: "Page: offers"}

    BuilderReferenceFactory._meta.model.objects.all().delete()
    BuilderDocument.objects.update(published_revision=None)
    late = DocumentUses()

    def published_first():
        BuilderReferenceFactory(
            kind=PRODUCT, target="7", document="page:offers"
        )
        BuilderDocument.objects.update(published_revision=F("draft_revision"))
        return iter(())

    with mock.patch.object(late, "_unpublished", published_first):
        assert late.of(PRODUCT, [7]) == {7: "Page: offers"}


def test_a_page_that_is_deleted_while_the_drafts_are_read():
    draft("page:a", hero())
    draft("page:b", hero(productId=7))
    uses = DocumentUses()
    found = uses._unpublished()
    next(found)
    BuilderDocument.objects.get(key="page:b").delete()

    assert list(found) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("write", ["save", "create"])
def test_no_document_changes_while_they_are_held(write):
    offers = draft("page:offers", hero())
    failures: list[BaseException] = []

    def writes() -> None:
        if write == "create":
            draft("page:new", hero(productId=7))
        else:
            BuilderDocument.objects.filter(pk=offers.pk).update(
                draft_revision=9
            )

    with transaction.atomic():
        hold_documents()
        writing = in_thread(writes, failures)
        assert writing.blocked_within(10)
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM builder_builderdocument")
            assert cursor.fetchone() == (1,)
    writing.finish(10)
    assert failures == []
