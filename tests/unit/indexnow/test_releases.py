"""A release of the page builder queues the pages it changed, at the address
that shows them, and no other."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from builder.services.publishing import create_release
from builder.storefront import pinned_catalogue
from indexnow.models import PendingUrl
from indexnow.releases import ANNOUNCED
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
                "template:gift-cards": 6,
                "template:search": 7,
                "template:content-page": 8,
                "template:message": 9,
                "template:not-found": 10,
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
            INDEXNOW_ENABLED=True,
            CATALOGUE_ENABLED=False,
            PROMOTIONS_ENABLED=False,
            LOYALTY_ENABLED=False,
        ),
    ):
        assert release(
            {
                "template:blog": 1,
                "template:blog-categories": 4,
                "template:products": 2,
                "template:offers": 5,
                "template:loyalty-program": 6,
                "template:home": 3,
            }
        ) == {"/"}


@pytest.mark.parametrize(
    ("name", "address", "plan", "switch"),
    [
        ("offers", "/offers", "promotions_enabled", "PROMOTIONS_ENABLED"),
        (
            "loyalty-program",
            "/loyalty-program",
            "loyalty_enabled",
            "LOYALTY_ENABLED",
        ),
    ],
)
def test_a_page_of_a_feature_is_announced_while_it_is_on(
    store, name, address, plan, switch
):
    setattr(store, plan, True)
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=setting_reader(INDEXNOW_ENABLED=True, **{switch: True}),
    ):
        assert release({f"template:{name}": 1}) == {address}
        setattr(store, plan, False)
        assert release({f"template:{name}": 2}) == set()


def test_nothing_is_queued_while_it_is_off(store):
    assert release({"page:sale": 1}) == set()


def test_a_page_not_at_its_own_name_is_announced_where_it_is(indexnow_on):
    """``/blog-categories`` only redirects."""
    assert release({"template:blog-categories": 1}) == {"/blog/categories"}


def test_a_page_of_another_design_is_not_announced_for_this_store(indexnow_on):
    """A design-only page type in ``ANNOUNCED`` is announced only for a store
    whose own catalogue has it."""
    assert release({"template:what-is-microlearning": 1}) == set()
    assert release({"page:what-is-microlearning": 1}) == set()

    with patch(
        "builder.storefront.pinned_catalogue",
        return_value=pinned_catalogue("webside"),
    ):
        assert release({"template:what-is-microlearning": 2}) == {
            "/what-is-microlearning"
        }


@pytest.mark.parametrize("design", ["default", "webside"])
def test_every_page_with_an_address_is_announced_or_kept_out(design):
    """A page type that comes with a pin fails here until someone says which:
    look at its route in the storefront (``robots``) and at
    ``FEATURE_GATED_ROUTES`` there."""
    kept_out = {"feedback", "gift-cards", "search", "withdrawal"}
    catalogue = pinned_catalogue(design)
    with_an_address = catalogue.templates - catalogue.templates_without_address

    assert kept_out <= with_an_address
    assert with_an_address - kept_out == {
        name for name in ANNOUNCED if name in catalogue.templates
    }


def test_the_pages_announced_are_pages_of_the_storefront():
    """A page type the storefront renames would not be announced any more."""
    assert ANNOUNCED.keys() <= pinned_catalogue("webside").templates
