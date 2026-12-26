"""What the admin's pages send for a phone: the stylesheet and the script do
the rest (``static/css/admin.css``, ``static/admin/js/button_names.js``)."""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import translation

from giftcard.factories import GiftCardFactory
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.models.history import OrderHistory
from order.models.item import OrderItem
from product.factories.product import ProductFactory
from tag.factories.tag import TagFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.page import Element, read_page
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture
def client():
    client = Client(headers={"accept-language": "en"})
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


def _page(client, name, *args, **query) -> Element:
    response = client.get(reverse(f"admin:{name}", args=args), query)
    assert response.status_code == 200
    return read_page(response.content.decode())


def _row(page: Element) -> Element:
    return page.one("table", id="result_list").all("tr", class_="data-row")[0]


def test_a_row_carries_its_card(client):
    order = OrderFactory(num_order_items=1)
    row = _row(_page(client, "order_order_changelist"))

    assert {
        cell.attrs["data-card"]: cell.attrs["data-label"]
        for cell in row.children
        if isinstance(cell, Element) and cell.attrs.get("data-card")
    } == {
        "tick": "",
        "title": "Order",
        "subtitle": "Created",
        "1": "Customer",
        "2": "Status",
        "3": "Total",
    }
    (title,) = row.one(data_card="title").all("a")
    assert title.words == f"#{order.pk}"
    assert title.attrs["href"] == reverse(
        "admin:order_order_change", args=[order.pk]
    )


def test_a_card_list_is_still_a_table_to_a_screen_reader(client):
    """A browser may take a table's meaning away with its ``display``, so
    each part says its role."""
    OrderFactory(num_order_items=1)
    table = _page(client, "order_order_changelist").one(
        "table", id="result_list"
    )

    assert table.attrs["role"] == "table"
    roles = {
        tag: {part.attrs.get("role") for part in table.all(tag)}
        for tag in ("thead", "tbody", "tr", "th", "td")
    }
    assert roles == {
        "thead": {"rowgroup"},
        "tbody": {"rowgroup"},
        "tr": {"row"},
        "th": {"columnheader", "rowheader"},
        "td": {"cell"},
    }


def test_the_sort_menu_offers_what_the_headers_sort_by(client):
    OrderFactory(num_order_items=1)
    page = _page(client, "order_order_changelist", o="-1")
    headers = {
        header.words: header.one(class_="text").one("a").attrs["href"]
        for header in page.one("thead").all("th", class_="sortable")
    }
    menu = page.one("details", class_="card-sort")
    links = {
        link.words: link.attrs["href"]
        for link in menu.all("a")
        if "card-sort-remove" not in link.classes
    }

    assert len(links) == 10
    # The sorted one also says which way.
    assert links.pop("Order descending") == headers.pop("Order")
    assert links == headers
    assert menu.one("summary").words == "Sort by: Order"
    assert menu.one("a", aria_current="true").words == "Order descending"
    assert menu.one("a", class_="card-sort-remove").attrs["title"] == (
        "Remove from sorting"
    )


def test_the_box_that_ticks_every_row_says_so(client):
    OrderFactory(num_order_items=1)
    page = _page(client, "order_order_changelist")
    label = page.one("thead").one("th", data_card="tick").one("label")
    assert label.words == "Select all"
    assert len(label.all("input", id="action-toggle")) == 1


def test_what_opens_the_details_of_a_row_is_a_button_with_a_name(client):
    GiftCardFactory()
    row = _row(_page(client, "giftcard_giftcard_changelist"))
    cell = row.one(data_card="open")
    button = cell.one("button", class_="row-details")

    assert "x-on:click" not in cell.attrs
    assert button.attrs["type"] == "button"
    assert button.attrs["aria-label"] == "Details"
    assert button.attrs["x-bind:aria-expanded"] == "rowOpen"
    assert button.attrs["x-on:click"] == "rowOpen = !rowOpen"


def test_a_row_that_is_dragged_has_its_handle_on_the_card(client):
    TagFactory()
    row = _row(_page(client, "tag_tag_changelist"))
    handle = row.one(data_card="move")
    assert "x-sort:handle" in handle.attrs
    assert "data-label" not in handle.attrs


@pytest.mark.parametrize("model", [OrderItem, OrderHistory])
def test_the_title_opens_the_record_where_another_column_links_elsewhere(
    client, model
):
    """The first column of these lists is a link to the order. Unfold put the
    record's own link around it, and a browser closes a link at the start of
    the next one: the record could not be opened from its list."""
    OrderItemFactory(order=OrderFactory(num_order_items=0))
    record = model.objects.order_by("pk").first()
    name = f"order_{model._meta.model_name}"
    row = _row(_page(client, f"{name}_changelist", id=record.pk))

    (title,) = row.one(data_card="title").all("a")
    assert title.attrs["href"].partition("?")[0] == reverse(
        f"admin:{name}_change", args=[record.pk]
    )
    assert title.words
    assert [link for link in row.all("a") if link.all("a")] == []


def test_the_browser_never_calls_the_window_wider_than_the_phone(client):
    """A page too wide for a moment made it zoom out, and Unfold opened the
    side menu over the page."""
    page = _page(client, "index")
    assert [
        each.attrs["content"] for each in page.all("meta", name="viewport")
    ] == ["width=device-width, initial-scale=1.0, minimum-scale=1.0"]


def test_the_menu_of_the_tabs_closes_after_a_choice(client):
    product = ProductFactory(num_images=0, num_reviews=0)
    page = _page(client, "product_product_change", product.pk)
    menu = page.one("nav", id="tabs-dropdown")
    button = page.one("button", aria_controls="tabs-dropdown")

    # The focus goes back to the button from a tab of this page, which the
    # menu hides; a link to another page takes it along.
    assert menu.attrs["x-on:click"] == (
        "openTabsDropdown = false; "
        "if ($event.target.closest('a[x-on\\\\:click]')) "
        "$refs.moreTabs.focus()"
    )
    # A row as tall as its text: a long name ran into the one below it.
    assert "*:max-h-[30px]" not in menu.classes
    assert button.attrs["aria-label"] == "More tabs"
    assert button.attrs["type"] == "button"
    assert button.attrs["x-ref"] == "moreTabs"
    (around,) = [
        each
        for each in page.all("div")
        if button in each.children and menu in each.children
    ]
    assert around.attrs["x-on:keydown.escape"] == (
        "if (openTabsDropdown) "
        "{ openTabsDropdown = false; $refs.moreTabs.focus() }"
    )
    # A click outside has already put the focus where it was made.
    assert around.attrs["x-on:click.outside"] == "openTabsDropdown = false"


@pytest.mark.parametrize("name", ["index", "admin_password_reset", "login"])
def test_every_page_has_the_words_for_the_buttons_with_an_icon(client, name):
    visitor = client if name == "index" else Client()
    with translation.override("el"):
        response = visitor.get(reverse(f"admin:{name}"))
    page = read_page(response.content.decode())

    words = page.one("template", id="admin-button-names").attrs
    assert words["data-icon-left-panel-open"] == "Μενού"
    assert words["data-icon-search"] == "Αναζήτηση"
    assert words["data-icon-more-horiz"] == "Περισσότερες ενέργειες"
    # The first page, not a house.
    assert words["data-icon-storefront"] == words["data-icon-hub"] == "Αρχική"
    assert "/static/admin/js/button_names.js" in {
        script.attrs.get("src") for script in page.all("script")
    }


def test_the_header_links_keep_their_words_beside_the_icon(client):
    page = _page(client, "index")
    assert {
        words.words for words in page.all("span", class_="header-link-text")
    } >= {"What's new"}
