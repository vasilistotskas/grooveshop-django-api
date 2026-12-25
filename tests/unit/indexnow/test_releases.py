"""A release of the page builder queues the pages it changed, at the address
that shows them, and no other."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from builder.services.publishing import create_release
from builder.storefront import pinned_catalogue
from indexnow.models import PendingUrl
from indexnow.releases import FEATURES, NOT_INDEXED
from tests.unit.indexnow.conftest import setting_reader

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _versions_that_are_only_numbers():
    """A release here names versions that hold nothing: what a release
    rebuilds from them is not what is tested."""
    with (
        patch("builder.references.rebuild_index"),
        patch("builder.page_text.rebuild"),
    ):
        yield


def release(versions: dict[str, int]) -> set[str]:
    """The pages the release of *versions* queued."""
    PendingUrl.objects.all().delete()
    create_release(None, versions, note="")
    return set(PendingUrl.objects.values_list("path", flat=True))


def test_a_page_added_changed_and_gone(indexnow_on):
    assert release({"page:sale": 1, "page:story": 2}) == {"/sale", "/story"}
    assert release({"page:sale": 3, "page:story": 2}) == {"/sale"}
    assert release({"page:story": 2}) == {"/sale"}
    # A rollback queues what it changed.
    assert release({"page:sale": 1, "page:story": 2}) == {"/sale"}


def test_the_fixed_pages_have_their_own_addresses(indexnow_on):
    assert release({"template:home": 1, "template:products": 2}) == {
        "/",
        "/products",
    }


def test_a_theme_a_header_and_the_same_versions_queue_nothing(indexnow_on):
    release({"page:sale": 1, "theme": 2, "group:header": 3})

    assert release({"page:sale": 1, "theme": 4, "group:header": 5}) == set()
    assert release({"page:sale": 1, "theme": 4, "group:header": 5}) == set()


def test_a_page_with_no_address_or_kept_out_of_search_queues_nothing(
    indexnow_on,
):
    assert (
        release(
            {
                "template:blog-post": 1,
                "template:product": 5,
                "template:feedback": 2,
                "page:withdrawal": 3,
                "page:checkout": 4,
            }
        )
        == set()
    )


def test_a_template_behind_the_stores_own_page_is_not_shown(indexnow_on):
    release({"template:contact": 1, "page:contact": 2})

    assert release({"template:contact": 3, "page:contact": 2}) == set()
    assert release({"template:contact": 3}) == {"/contact"}


def test_a_page_of_a_feature_that_is_off_queues_nothing(store):
    store.blog_enabled = False
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=setting_reader(
            INDEXNOW_ENABLED=True, CATALOGUE_ENABLED=False
        ),
    ):
        assert release(
            {"template:blog": 1, "template:products": 2, "template:home": 3}
        ) == {"/"}


def test_nothing_is_queued_while_it_is_off(store):
    assert release({"page:sale": 1}) == set()


def test_the_pages_named_here_are_pages_of_the_storefront():
    """A page type the storefront renames would be announced again."""
    named = NOT_INDEXED | FEATURES.keys()

    assert named <= pinned_catalogue("default").templates
