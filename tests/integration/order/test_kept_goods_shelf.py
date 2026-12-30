"""The units of an order whose sale is put back (#1488): only what the customer
kept leaves the shelf. The rows are U1 to U3 of ``docs/order/kept-goods.md``."""

from __future__ import annotations

from decimal import Decimal
from html import unescape

import pytest
from django.test import Client
from django.urls import reverse

from order.enum.status import OrderStatus
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import (
    KeptGoodsRefused,
    customer_kept_the_goods,
)
from order.models import Order, OrderItem, StockLog
from order.models.withdrawal import OrderWithdrawalItem
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService
from product.models import Product
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.integration.order.test_cash_after_close import (
    GIFT,
    _collected,
    _order,
    _refund,
)
from tests.integration.order.test_kept_goods import (
    _closes,
    _gives_the_card_back,
    _now,
    _shipped,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.withdrawals import (
    accepted_statement,
    delivered_to_the_customer,
)
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_weasyprint", "aade"),
    pytest.mark.assert_english,
]

SHELF = 5


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake:
        yield fake


def _of(units: int, *, gift: Decimal = Decimal(0)) -> tuple[Order, OrderItem]:
    """An order of one line of *units*, which have left the shelf."""
    order = _order(gift=gift)
    order.items.update(quantity=units, price=Decimal(124) / units)
    item = order.items.get()
    Product.objects.filter(pk=item.product_id).update(stock=SHELF)
    _shipped(order)
    return order, item


def _shelf(item: OrderItem) -> tuple[int, int, bool]:
    item.refresh_from_db()
    stock = Product.objects.values_list("stock", flat=True).get(
        pk=item.product_id
    )
    return stock - SHELF, item.refunded_quantity, item.is_refunded


def test_u1_what_a_cancel_put_back(django_capture_on_commit_callbacks):
    order = _order()
    item = order.items.get()
    kept_goods.StockManager.increment_stock(item.product_id, 2, order.pk)
    order.status = OrderStatus.CANCELED
    order.save()
    _collected(order)
    before = Product.objects.get(pk=item.product_id).stock
    sale = kept_goods.describe(_now(order))
    assert (sale.units_back, sale.unclear) == (2, ())

    customer_kept_the_goods(order)

    assert Product.objects.get(pk=item.product_id).stock == before - 2


def test_u2_what_a_refund_by_lines_paid_for_stays():
    """V6: the customer sent one back and got its price, then the order closed
    and its other unit turned out to be sold."""
    order, item = _of(2, gift=Decimal(62))
    RefundService.refund_order(
        delivered_to_the_customer(order),
        lines=[(item, 1)],
        repayment_reference="",
    )
    item.refund(1, performed_by=None)
    order = _now(order)
    _closes(order)
    _collected(order)
    assert _shelf(item) == (1, 1, False)
    sale = kept_goods.describe(_now(order))
    assert (sale.units_back, sale.unclear) == (0, ())

    customer_kept_the_goods(order)

    assert _shelf(item) == (1, 1, False)
    invoice = _now(order).invoice
    assert invoice is not None
    assert invoice.total.amount == Decimal(62)


def test_u1_not_a_restock_from_before_its_line_was_kept():
    """Releases before ``StockLog.order_item`` wrote none on a restock. It is
    the line's, as ``refunded_quantity`` says, and no cancel's."""
    order, item = _of(1)
    _closes(order)
    item.refund(1, performed_by=None)
    StockLog.objects.filter(order=order).update(order_item=None)
    _collected(order)
    assert _shelf(item) == (1, 1, True)
    sale = kept_goods.describe(_now(order))
    assert (sale.units_back, [line.pk for line in sale.unclear]) == (
        0,
        [item.pk],
    )

    customer_kept_the_goods(order, came_back={item.pk: 0})

    assert _shelf(item) == (0, 0, False)


def test_u2_u3_the_rest_of_the_line_is_asked_about():
    order, item = _of(2, gift=Decimal(62))
    RefundService.refund_order(
        delivered_to_the_customer(order),
        lines=[(item, 1)],
        repayment_reference="",
    )
    _closes(_now(order))
    item.refund(2, performed_by=None)
    _collected(order)
    assert _shelf(item) == (2, 2, True)
    [line] = kept_goods.describe(_now(order)).unclear
    assert (line.came_back, line.restocked) == (1, 2)
    # The one that was refunded did come back, whatever staff say.
    with pytest.raises(KeptGoodsRefused, match="Say how many of the 2"):
        customer_kept_the_goods(order, came_back={item.pk: 0})

    customer_kept_the_goods(order, came_back={item.pk: 1})

    assert _shelf(item) == (1, 1, False)


class TestU3WhenNoRefundNamesThem:
    @pytest.fixture(params=["nothing yet", "cash", "gift card"])
    def unclear(self, request):
        """Three units restocked: the goods came first and no refund followed
        yet, or an amount went back (V2 and V4)."""
        by_card = request.param == "gift card"
        order, item = _of(3, gift=GIFT if by_card else Decimal(0))
        _closes(order)
        item.refund(3, performed_by=None)
        if by_card:
            _gives_the_card_back(order)
        _collected(order)
        if request.param == "cash":
            _refund(order, "TRX-1", "41.33")
        return order, item

    def test_nobody_said(self, unclear):
        order, item = unclear
        sale = kept_goods.describe(_now(order))
        assert sale.units_back == 0
        assert [
            (line.pk, line.restocked, line.came_back) for line in sale.unclear
        ] == [(item.pk, 3, 0)]
        for answer in (None, {}, {item.pk: 4}, {item.pk: -1}):
            with pytest.raises(KeptGoodsRefused, match="Say how many of the 3"):
                customer_kept_the_goods(order, came_back=answer)

        assert _now(order).sale_restored_at is None
        assert _shelf(item) == (3, 3, True)

    @pytest.mark.parametrize("came_back", [0, 1, 3])
    def test_staff_say_how_many(self, unclear, came_back):
        order, item = unclear

        customer_kept_the_goods(order, came_back={item.pk: came_back})

        assert _shelf(item) == (came_back, came_back, came_back == 3)

    def test_the_window_asks(self, unclear):
        order, item = unclear
        staff = Client()
        staff.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )
        url = reverse("admin:order_order_put_sale_back", args=[order.pk])
        page = staff.get(url)
        said = " ".join(unescape(page.content.decode()).split())
        name = f"quantity_{item.pk}"
        field = page.context["form"].fields[name]
        assert (field.initial, field.min_value, field.max_value) == (None, 0, 3)
        assert f"How many of “{item.product_name}” came back to you?" in said
        assert "3 were put back into stock" in said
        answer = {
            "shown": page.context["form"]["shown"].value(),
            "_form_submitted": "on",
        }

        for wrong in ({}, {name: ""}, {name: "4"}):
            staff.post(url, answer | wrong)
            assert _now(order).sale_restored_at is None

        staff.post(url, answer | {name: "1"})

        assert _now(order).sale_restored_at is not None
        assert _shelf(item) == (1, 1, False)


def test_a_withdrawal_statement_counts_no_more_than_came_back():
    """Two statements had one unit each restocked, and one came back: the
    second can be restocked again when its unit does."""
    order, item = _of(3)
    delivered = delivered_to_the_customer(order)
    first, second = (accepted_statement(delivered, (item, 1)) for _ in range(2))
    item.refund(2, performed_by=None)
    for statement in (first, second):
        WithdrawalService.record_restock(delivered, statement.pk, {item.pk: 1})
    _closes(_now(order))
    _collected(order)
    _refund(order, "TRX-1", "41.33")

    customer_kept_the_goods(order, came_back={item.pk: 1})

    assert list(
        OrderWithdrawalItem.objects.filter(order_item=item)
        .order_by("pk")
        .values_list("restocked", flat=True)
    ) == [1, 0]
