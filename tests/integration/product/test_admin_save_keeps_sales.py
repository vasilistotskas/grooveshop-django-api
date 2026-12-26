"""A product's page saved in the admin after the product sold (#1401).

The page is open while the shop sells: what it posts is what it showed when
it was opened. A number nobody edited is not written, and an edit of one that
moved meanwhile is refused with both numbers in the message.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.urls import reverse
from django_tenants.utils import schema_context
from djmoney.money import Money

from order.enum.stock_log_reason import StockLogReason
from order.inventory.stock import StockManager
from order.models.stock_log import StockLog
from product.admin.product import ProductAdmin
from product.factories.product import ProductFactory
from product.forms import PHOTOS_AGAIN, STOCK_MOVED, STOCK_NOT_KNOWN
from product.models.product import Product
from product.signals import product_back_in_stock
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import form_data
from tests.utils.concurrency import in_thread
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff():
    return UserAccountFactory(admin=True)


@pytest.fixture
def client(staff):
    client = Client()
    client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client


@pytest.fixture
def product():
    return ProductFactory(
        price=Money(Decimal("9.90"), "EUR"),
        discount_percent=Decimal(0),
        stock=3,
        low_stock_threshold=1,
        num_images=0,
        num_reviews=0,
    )


def page_of(product):
    return reverse("admin:product_product_change", args=[product.pk])


def shown(client, url):
    """What the page at *url* would post if it were saved as it is."""
    page = client.get(url)
    assert page.status_code == 200
    data = form_data(page.context["adminform"].form)
    for inline in page.context.get("inline_admin_formsets", ()):
        data.update(form_data(inline.formset.management_form))
        for form in inline.formset.forms:
            data.update(form_data(form))
    return data


def sell(product, units=3):
    StockManager.adjust_stock(product, -units, reason="order")


def log_of(product):
    return list(
        StockLog.objects.filter(product=product)
        .order_by("pk")
        .values_list(
            "operation_type",
            "stock_before",
            "stock_after",
            "reason_code",
            "reason",
        )
    )


SOLD = (StockLog.OPERATION_DECREMENT, 3, 0, "", "order")


def manual(before, after):
    return (
        StockLog.OPERATION_INCREMENT
        if after > before
        else StockLog.OPERATION_DECREMENT,
        before,
        after,
        StockLogReason.MANUAL_ADJUSTMENT,
        "",
    )


def test_an_edit_of_another_field_keeps_the_sales_made_meanwhile(
    client, product
):
    url = page_of(product)
    data = shown(client, url)
    sell(product)
    told = []

    def tell(sender, instance, **kwargs):
        told.append(instance.pk)

    product_back_in_stock.connect(tell)
    try:
        response = client.post(url, {**data, "low_stock_threshold": 2})
    finally:
        product_back_in_stock.disconnect(tell)

    assert response.status_code == 302
    product.refresh_from_db()
    assert (product.stock, product.low_stock_threshold) == (0, 2)
    assert log_of(product) == [SOLD]
    assert told == []


def test_an_edited_stock_is_one_log_row_of_the_staff_member(
    client, product, staff
):
    response = client.post(
        page_of(product),
        {
            **shown(client, page_of(product)),
            "stock": 10,
            "low_stock_threshold": 2,
        },
    )

    assert response.status_code == 302
    product.refresh_from_db()
    assert (product.stock, product.low_stock_threshold) == (10, 2)
    assert log_of(product) == [manual(3, 10)]
    row = StockLog.objects.get(product=product)
    assert row.performed_by_staff_id == staff.pk
    assert product.changed_by_id == staff.pk
    # Saved by ``StockManager``, not by the row's own save.
    assert [
        (row.stock, row.history_change_reason)
        for row in product.history.order_by("history_id")
    ][-2:] == [(3, None), (10, "StockManager: set_stock")]


def test_an_edited_stock_that_moved_is_refused_with_both_numbers(
    client, product
):
    url = page_of(product)
    data = shown(client, url)
    sell(product, 1)

    response = client.post(
        url,
        {
            **data,
            "stock": 10,
            "low_stock_threshold": 2,
            "name": "Typed name",
        },
    )

    assert response.status_code == 200
    form = response.context["adminform"].form
    refusal = STOCK_MOVED % {"typed": 10, "seen": 3, "now": 2}
    assert form.errors == {"stock": [refusal]}
    product.refresh_from_db()
    assert (product.stock, product.low_stock_threshold) == (2, 1)
    # What staff typed is still on the page, beside the stock of now.
    again = form_data(form)
    assert (again["name"], str(again["low_stock_threshold"])) == (
        "Typed name",
        "2",
    )
    page = response.content.decode()
    assert 'name="stock" value="2"' in page
    assert 'name="initial-stock" value="2"' in page

    # Saved again as it stands, it keeps the stock of now; typed again, it is
    # a decision made on that number.
    again["stock"] = again["initial-stock"] = 2
    assert client.post(url, {**data, **again}).status_code == 302
    product.refresh_from_db()
    assert (product.stock, product.low_stock_threshold) == (2, 2)
    again["stock"] = 10
    assert client.post(url, {**data, **again}).status_code == 302
    product.refresh_from_db()
    assert product.stock == 10


def test_a_refused_save_keeps_the_rows_of_the_inlines(client, product):
    url = page_of(product)
    data = shown(client, url)
    prefix = "highlights"
    assert data[f"{prefix}-TOTAL_FORMS"] == 0
    sell(product, 1)

    response = client.post(
        url,
        {
            **data,
            "stock": 10,
            f"{prefix}-TOTAL_FORMS": 1,
            f"{prefix}-0-text": "Typed highlight",
            f"{prefix}-0-sort_order": 0,
            f"{prefix}-0-product": product.pk,
        },
    )

    assert response.status_code == 200
    assert product.highlights.count() == 0
    [rows] = [
        inline.formset
        for inline in response.context["inline_admin_formsets"]
        if inline.formset.prefix == prefix
    ]
    assert rows.forms[0]["text"].value() == "Typed highlight"


def test_a_refused_save_says_that_new_photos_are_chosen_again(client, product):
    url = page_of(product)
    data = shown(client, url)
    sell(product, 1)

    response = client.post(
        url,
        {
            **data,
            "stock": 10,
            "images-TOTAL_FORMS": 1,
            "images-0-product": product.pk,
            "images-0-image": SimpleUploadedFile("photo.png", b"a photo"),
        },
    )

    assert response.context["adminform"].form.errors == {
        "stock": [
            STOCK_MOVED % {"typed": 10, "seen": 3, "now": 2},
            str(PHOTOS_AGAIN),
        ]
    }


def test_a_save_refused_for_another_field_shows_the_stock_of_now(
    client, product
):
    url = page_of(product)
    data = shown(client, url)
    sell(product, 1)

    response = client.post(url, {**data, "price_0": "1.234"})

    form = response.context["adminform"].form
    assert list(form.errors) == ["price"]
    assert form["stock"].value() == "2"
    assert 'name="initial-stock" value="2"' in response.content.decode()


def test_the_second_click_on_save_is_not_refused(client, product):
    url = page_of(product)
    data = {**shown(client, url), "stock": 10}

    assert client.post(url, data).status_code == 302
    assert client.post(url, data).status_code == 302

    product.refresh_from_db()
    assert product.stock == 10
    assert log_of(product) == [manual(3, 10)]


@pytest.mark.parametrize("says", [None, "", "many"])
def test_a_page_that_does_not_say_what_it_showed_never_moves_the_stock(
    client, product, says
):
    url = page_of(product)
    data = shown(client, url)
    if says is None:
        del data["initial-stock"]
    else:
        data["initial-stock"] = says
    sell(product)

    response = client.post(url, data)

    assert response.context["adminform"].form.errors == {
        "stock": [STOCK_NOT_KNOWN % {"typed": 3, "now": 0}]
    }
    product.refresh_from_db()
    assert product.stock == 0


def test_the_history_revert_leaves_what_the_shop_moved(client, product):
    product.low_stock_threshold = 5
    product.save()
    first = product.history.earliest("history_date")
    sell(product)
    Product.objects.filter(pk=product.pk).update(
        view_count=77, click_score=8, low_stock_alert_sent=True
    )
    url = reverse(
        "admin:product_product_simple_history",
        args=[product.pk, first.history_id],
    )
    data = shown(client, url)
    assert data["stock"] == 0

    response = client.post(url, data)

    assert response.status_code == 302
    product.refresh_from_db()
    assert product.low_stock_threshold == 1
    assert (
        product.stock,
        product.view_count,
        product.click_score,
        product.low_stock_alert_sent,
    ) == (0, 77, 8, True)
    assert log_of(product) == [SOLD]


def test_going_on_sale_with_new_stock_tells_of_the_restock_once(
    client, product
):
    """The product sold out, was hidden, and returns with stock in one save,
    which writes the stock and the rest apart."""
    sell(product)
    product.refresh_from_db()
    product.active = False
    product.save()
    url = page_of(product)
    data = shown(client, url)
    told = []

    def tell(sender, instance, **kwargs):
        told.append((instance.pk, instance.stock))

    product_back_in_stock.connect(tell)
    try:
        response = client.post(url, {**data, "active": "on", "stock": 4})
    finally:
        product_back_in_stock.disconnect(tell)

    assert response.status_code == 302
    assert told == [(product.pk, 4)]
    assert log_of(product) == [SOLD, manual(0, 4)]


def test_hiding_and_emptying_a_product_in_one_save_keeps_what_was_seen(
    client, product
):
    """Shoppers saw it in stock last, so its return is no restock to them."""
    url = page_of(product)
    data = {**shown(client, url), "stock": 0}
    data.pop("active")
    told = []

    def tell(sender, instance, **kwargs):
        told.append(instance.pk)

    product_back_in_stock.connect(tell)
    try:
        assert client.post(url, data).status_code == 302
        product.refresh_from_db()
        assert (product.active, product.stock) == (False, 0)
        assert product.off_sale_stock == 3
        back = {**shown(client, url), "active": "on", "stock": 5}
        assert client.post(url, back).status_code == 302
    finally:
        product_back_in_stock.disconnect(tell)

    product.refresh_from_db()
    assert (product.active, product.stock, told) == (True, 5, [])


@pytest.mark.parametrize("method", ["get", "post"])
def test_the_history_page_asks_for_the_change_permission(
    client, product, method
):
    """Who may only see products reads it, and saves nothing."""
    url = reverse(
        "admin:product_product_simple_history",
        args=[product.pk, product.history.latest().history_id],
    )
    data = {**shown(client, url), "low_stock_threshold": 9, "stock": 7}

    with patch.object(
        ProductAdmin, "has_change_permission", return_value=False
    ):
        response = getattr(client, method)(url, data)

    assert response.status_code == {"get": 200, "post": 403}[method]
    product.refresh_from_db()
    assert (product.low_stock_threshold, product.stock) == (1, 3)


def test_a_price_set_with_the_stock_that_sells_out_was_never_offered(
    client, product
):
    url = page_of(product)
    response = client.post(
        url, {**shown(client, url), "stock": 0, "price_0": "5"}
    )

    assert response.status_code == 302
    offered = product.price_spells.filter(on_sale=True)
    product.refresh_from_db()
    assert product.effective_price not in offered.values_list(
        "price", flat=True
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("page", ["change", "revert"])
def test_a_sale_waits_for_the_save_that_is_under_way(client, product, page):
    """It would else commit between the read of the row and its save, which
    writes the whole row."""
    url = page_of(product)
    if page == "revert":
        url = reverse(
            "admin:product_product_simple_history",
            args=[product.pk, product.history.latest().history_id],
        )
    data = shown(client, url)
    schema = connection.schema_name
    failures: list[BaseException] = []
    sales = []

    def sale() -> None:
        with schema_context(schema):
            sell(product, 1)

    clean = Product.clean

    def clean_as_a_sale_comes(self):
        sales.append(in_thread(sale, failures))
        assert sales[-1].blocked_within(10)
        clean(self)

    with patch.object(Product, "clean", clean_as_a_sale_comes):
        response = client.post(url, {**data, "low_stock_threshold": 2})
    for worker in sales:
        worker.finish(10)

    assert response.status_code == 302
    assert (failures, len(sales)) == ([], 1)
    product.refresh_from_db()
    assert (product.stock, product.low_stock_threshold) == (2, 2)
    assert log_of(product) == [
        (StockLog.OPERATION_DECREMENT, 3, 2, "", "order")
    ]


@pytest.mark.django_db(transaction=True)
def test_a_bulk_edit_logs_no_stock_that_nobody_moved(client, product):
    """A sale that comes while the rows are being saved waits: the history
    row of a save copies the row as it was read."""
    other = ProductFactory(num_images=0, num_reviews=0, stock=5)
    first, second = sorted([product, other], key=lambda row: row.pk)
    stock = second.stock
    schema = connection.schema_name
    failures: list[BaseException] = []
    sales = []

    def sale() -> None:
        with schema_context(schema):
            sell(second, 1)

    save = Product.save

    def save_as_a_sale_comes(self, *args, **kwargs):
        if self.pk == first.pk:
            sales.append(in_thread(sale, failures))
            assert sales[-1].blocked_within(10)
        save(self, *args, **kwargs)

    with patch.object(Product, "save", save_as_a_sale_comes):
        response = client.post(
            reverse("admin:product_product_changelist"),
            {
                "action": "make_inactive",
                "_selected_action": [first.pk, second.pk],
            },
        )
    for worker in sales:
        worker.finish(10)

    assert response.status_code == 302
    assert (failures, len(sales)) == ([], 1)
    second.refresh_from_db()
    assert (second.active, second.stock) == (False, stock - 1)
    assert log_of(second) == [
        (StockLog.OPERATION_DECREMENT, stock, stock - 1, "", "order")
    ]
