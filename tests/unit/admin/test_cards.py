"""A list's row as a card on a phone (``admin.cards``)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib import admin as django_admin
from django.contrib.admin.sites import all_sites
from django.utils.safestring import mark_safe

from admin.base import BaseModelAdmin
from admin.cards import (
    CARD_COLUMNS_MAX,
    card_cell,
    card_columns,
    card_list,
    card_places,
)
from admin.platform_site import platform_admin_site

# ``all_sites`` is a WeakSet, whose order differs between processes: sorted,
# so every pytest-xdist worker collects the same parameters in one order.
LISTS = sorted(
    (
        (f"{site.name}:{model._meta.label}", model_admin)
        for site in all_sites
        for model, model_admin in site._registry.items()
    ),
    key=lambda pair: pair[0],
)
IDS = [label for label, _ in LISTS]


def test_the_walk_sees_both_sites():
    assert {django_admin.site, platform_admin_site} <= set(all_sites)
    assert "admin:order.Order" in IDS
    assert f"{platform_admin_site.name}:tenant.Tenant" in IDS


@pytest.mark.parametrize("model_admin", [each for _, each in LISTS], ids=IDS)
def test_a_card_names_columns_of_its_own_list(model_admin):
    chosen = list(getattr(model_admin, "card_columns", ()))
    assert len(set(chosen)) == len(chosen) <= CARD_COLUMNS_MAX
    # Under the title or on a line, never both.
    if subtitle := getattr(model_admin, "card_subtitle", ""):
        chosen.append(subtitle)
        assert len(set(chosen)) == len(chosen)
    assert [
        column for column in chosen if column not in model_admin.list_display
    ] == []


def _title_opens_the_record(model_admin) -> bool:
    links = model_admin.list_display_links
    if links is None:  # Django's way to say that no column links.
        return False
    title = card_columns(model_admin, model_admin.list_display)[0]
    return title in (links or model_admin.list_display[:1])


@pytest.mark.parametrize("model_admin", [each for _, each in LISTS], ids=IDS)
def test_the_title_of_a_card_opens_its_record(model_admin):
    assert _title_opens_the_record(model_admin)


@pytest.mark.parametrize(
    ("links", "opens"),
    [((), True), (("a",), True), (("b",), False), (None, False)],
)
def test_a_list_without_links_has_no_title_that_opens(links, opens):
    model_admin = SimpleNamespace(
        list_display=["a", "b"], list_display_links=links
    )
    assert _title_opens_the_record(model_admin) is opens


def _edited_off_the_card(model_admin) -> list[str]:
    """The columns edited in the list that its card leaves out. The one that
    keeps the order is edited by dragging, and hidden on every screen."""
    shown = card_columns(model_admin, model_admin.list_display)
    dragged = getattr(model_admin, "ordering_field", None)
    return [
        column
        for column in model_admin.list_editable
        if column not in shown and column != dragged
    ]


@pytest.mark.parametrize("model_admin", [each for _, each in LISTS], ids=IDS)
def test_what_a_list_edits_in_place_is_on_its_card(model_admin):
    """A phone shows the "Save" of such a list, with nothing to save."""
    assert _edited_off_the_card(model_admin) == []


def test_the_walk_sees_the_lists_edited_in_place():
    edited = {
        label
        for label, model_admin in LISTS
        if set(model_admin.list_editable)
        - {getattr(model_admin, "ordering_field", None)}
    }
    assert {
        "admin:blog.BlogComment",
        "admin:blog.BlogPost",
        "admin:blog.BlogTag",
        "admin:page_config.ContentPage",
        "admin:tag.Tag",
    } <= edited


@pytest.mark.parametrize(
    ("label", "columns"),
    [
        (
            "admin:order.Order",
            ["number", "customer", "status_label", "total"],
        ),
        (
            "admin:product.Product",
            ["product_info", "pricing_info", "stock_status", "active"],
        ),
        (
            "admin:user.UserAccount",
            [
                "identity",
                "contact_info_display",
                "last_activity",
                "created_at",
            ],
        ),
        (
            "admin:product.ProductReview",
            [
                "product_header",
                "rating_display",
                "comment_excerpt",
                "status_label",
            ],
        ),
        (
            "admin:newsletter.NewsletterCampaign",
            ["name_display", "status", "moment_display", "sent_display"],
        ),
        (
            "admin:blog.BlogPost",
            [
                "title_display",
                "publish_status_label",
                "published_at",
                "featured",
            ],
        ),
        (
            "admin:product.ProductCategory",
            [
                "category_info",
                "active",
                "products_count_display",
                "subcategories_display",
            ],
        ),
    ],
)
def test_the_lists_staff_work_in_have_their_card_chosen(label, columns):
    model_admin = dict(LISTS)[label]
    assert card_columns(model_admin, model_admin.list_display) == columns


SHOWN = ["action_checkbox", "a", "b", "c", "d", "e"]


def test_without_a_choice_the_first_four_columns_are_the_card():
    assert BaseModelAdmin.card_columns == ()
    unchosen = SimpleNamespace(card_columns=())
    package = SimpleNamespace()
    for model_admin in (unchosen, package):
        assert card_places(model_admin, SHOWN) == [
            "tick",
            "title",
            "1",
            "2",
            "3",
            "",
        ]


def test_the_places_follow_the_choice_and_not_the_order_of_the_table():
    model_admin = SimpleNamespace(card_columns=("c", "e", "a"))
    assert card_places(model_admin, SHOWN) == [
        "tick",
        "2",
        "",
        "title",
        "",
        "1",
    ]


def test_the_column_that_only_keeps_the_order_takes_no_line():
    """Unfold draws it and hides it: the card of a tag was a line short."""
    dragged = SimpleNamespace(ordering_field="b", hide_ordering_field=True)
    assert card_columns(dragged, SHOWN) == ["a", "c", "d", "e"]
    dragged.hide_ordering_field = False
    assert card_columns(dragged, SHOWN) == ["a", "b", "c", "d"]


def test_an_order_has_its_date_under_its_number():
    order = dict(LISTS)["admin:order.Order"]
    places = dict(
        zip(
            order.list_display,
            card_places(order, order.list_display),
            strict=True,
        )
    )
    assert {name: place for name, place in places.items() if place} == {
        "number": "title",
        "created": "subtitle",
        "customer": "1",
        "status_label": "2",
        "total": "3",
    }


def test_a_column_this_reader_does_not_see_is_not_on_the_card():
    model_admin = SimpleNamespace(card_columns=("a", "x", "d"))
    assert card_columns(model_admin, SHOWN) == ["a", "d"]


@pytest.mark.parametrize(
    ("cell", "marked"),
    [
        (
            '<td class="field-a">1</td>',
            (
                '<td role="cell" data-card="1" data-label="A &amp; &quot;b&quot;"'
                ' class="field-a">1</td>'
            ),
        ),
        (
            '<th class="field-a">1</th>',
            (
                '<th role="rowheader" data-card="1"'
                ' data-label="A &amp; &quot;b&quot;" class="field-a">1</th>'
            ),
        ),
        (
            "<td>1</td>",
            (
                '<td role="cell" data-card="1" data-label="A &amp; &quot;b&quot;"'
                ">1</td>"
            ),
        ),
    ],
)
def test_a_cell_gets_its_role_its_place_and_the_name_of_its_column(
    cell, marked
):
    assert card_cell(mark_safe(cell), "1", 'A & "b"') == marked


def test_a_cell_beyond_the_columns_is_left_off_the_card():
    """A list edited in place whose key is not hidden has a cell more than
    it has columns."""
    rows = card_list(
        SimpleNamespace(),
        ["a"],
        [{"text": "name", "sortable": False}],
        [[mark_safe("<td>1</td>"), mark_safe("<td>7</td>")]],
    )["rows"]
    assert rows[0]["cells"] == [
        '<td role="cell" data-card="title" data-label="Name">1</td>',
        '<td role="cell" data-card="" data-label="">7</td>',
    ]


def test_the_stylesheet_places_every_part_of_a_card():
    css = (Path(settings.SRC_DIR) / "static/css/admin.css").read_text(
        encoding="utf-8"
    )
    placed = set(re.findall(r'tbody \[data-card="(\w+)"\] \{', css))
    assert placed == {
        "title",
        "subtitle",
        "move",
        "open",
        "tick",
        "1",
        "2",
        "3",
    }
