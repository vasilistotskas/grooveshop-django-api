"""The turnover page's section on receipts and months, and its two exports.

Which documents are in it is pinned in
``tests/integration/order/test_month_edges.py``; this is how the page, the CSV
and the XLSX show them.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext
from djmoney.money import Money
from openpyxl import load_workbook

from admin import turnover_receipts
from admin.displays import money
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models import Invoice, Order
from order.models.invoice import MyDataStatus
from order.reporting.month_edges import Edge
from product.factories import ProductFactory
from tenant.enum import TenantMembershipRole
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.turnover import snapshot_sale
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

D = Decimal
FEBRUARY = {
    "start": "2026-02-01",
    "end": "2026-02-28",
    "bucket": "month",
    "compare": "",
    "group": "",
}
MARCH = {**FEBRUARY, "start": "2026-03-01", "end": "2026-03-31"}


@pytest.fixture
def client():
    tenant = store_tenant("turnover_receipts")
    previous = bind_store_tenant(tenant)
    client = Client()
    client.force_login(
        store_staff(tenant, role=TenantMembershipRole.ADMIN),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    yield client
    unbind_store_tenant(previous)


def _sale() -> Order:
    """124.00 at 24%, whose parcel left on 2 March."""
    order = OrderFactory(
        num_order_items=0,
        document_type=OrderDocumentTypeEnum.RECEIPT,
        status=OrderStatus.DELIVERED,
        payment_status=PaymentStatus.COMPLETED,
        shipping_price=Money(D(0), "EUR"),
        payment_method_fee=Money(D(0), "EUR"),
    )
    order.items.create(
        product=ProductFactory(vat=VatFactory(value=D(24))),
        price=Money(D("124.00"), "EUR"),
        quantity=1,
        vat_rate=D(24),
    )
    return snapshot_sale(order, datetime(2026, 3, 2, 12, tzinfo=UTC))


def _receipt(order: Order) -> Invoice:
    """Its receipt, issued on 27 February."""
    return Invoice.objects.create(
        order=order,
        invoice_number=f"INV-2026-{order.pk:06d}",
        issue_date=date(2026, 2, 27),
        subtotal=Money(D("100.00"), "EUR"),
        total_vat=Money(D("24.00"), "EUR"),
        total=Money(D("124.00"), "EUR"),
        mydata_status=MyDataStatus.CONFIRMED,
        mydata_mark=400001234567890 + order.pk,
    )


@pytest.fixture
def receipt() -> Invoice:
    return _receipt(_sale())


def _el(message) -> str:
    """``message`` in Greek: the language the admin is served in."""
    with translation.override("el"):
        return gettext(message)


def _label(edge: Edge) -> str:
    with translation.override("el"):
        return str(edge.label)


def _cells(row) -> list[str]:
    return [str(c["content"] if isinstance(c, dict) else c) for c in row]


def _csv(response) -> list[list[str]]:
    return list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))


def test_the_page_names_the_receipt_of_a_parcel_that_left_later(
    client, receipt
):
    response = client.get(reverse("admin:turnover"), FEBRUARY)

    assert response.status_code == 200
    section = response.context["receipts"]
    with translation.override("el"):
        amounts = [money(D("100")), money(D("24")), money(D("124"))]
        nothing = [money(D(0))] * 3
    summary = [_cells(row) for row in section["summary"]["rows"]]
    assert [row[0] for row in summary] == [_label(edge) for edge in Edge]
    assert summary[0][2:] == ["1", *amounts]
    assert all(row[2:] == ["0", *nothing] for row in summary[1:])

    [listed] = section["lists"]
    assert listed["title"] == f"{_label(Edge.NOT_LEFT)} (1)"
    [row, total] = [_cells(row) for row in listed["table"]["rows"]]
    change = reverse("admin:order_order_change", args=[receipt.order_id])
    assert f'href="{change}"' in row[0]
    assert f"#{receipt.order_id}" in row[0]
    assert row[1:] == [
        receipt.invoice_number,
        str(receipt.mydata_mark),
        "27/02/2026",
        "02/03/2026",
        *amounts,
    ]
    assert total == [_el("Total"), "", "", "", "", *amounts]
    html = response.content.decode()
    assert str(receipt.mydata_mark) in html
    assert reverse("admin:turnover-receipts-csv") in html


def test_a_store_with_no_receipts_of_its_own_sees_no_section(client):
    _sale()

    page = client.get(reverse("admin:turnover"), MARCH)
    workbook = client.get(reverse("admin:turnover-xlsx"), MARCH)
    text = client.get(reverse("admin:turnover-receipts-csv"), MARCH)

    assert page.context["receipts"] is None
    assert reverse("admin:turnover-receipts-csv") not in page.content.decode()
    assert load_workbook(io.BytesIO(workbook.content)).sheetnames == [
        _el("Turnover")
    ]
    assert text.status_code == 404


def test_the_csv_lists_every_document_and_the_total_of_every_list(
    client, receipt
):
    response = client.get(reverse("admin:turnover-receipts-csv"), FEBRUARY)

    assert response.status_code == 200
    assert (
        'filename="turnover-receipts-2026-02-01-2026-02-28.csv"'
        in response["Content-Disposition"]
    )
    headings, *rows = _csv(response)
    assert headings == [
        _el(name)
        for name in (
            "List",
            "Order",
            "Receipt or credit document",
            "MARK",
            "Issue Date",
            "Left the store",
            "Returned",
            "Net",
            "VAT",
            "Gross",
        )
    ]
    total = _el("Total (%(count)s)")
    first = _label(Edge.NOT_LEFT)
    assert rows == [
        [
            first,
            str(receipt.order_id),
            receipt.invoice_number,
            str(receipt.mydata_mark),
            "2026-02-27",
            "2026-03-02",
            "",
            "100.00",
            "24.00",
            "124.00",
        ],
        [first, total % {"count": 1}, *[""] * 5, "100.00", "24.00", "124.00"],
        *(
            [
                _label(edge),
                total % {"count": 0},
                *[""] * 5,
                "0.00",
                "0.00",
                "0.00",
            ]
            for edge in Edge
            if edge != Edge.NOT_LEFT
        ),
    ]


def test_the_xlsx_has_them_on_a_sheet_of_their_own(client, receipt):
    response = client.get(reverse("admin:turnover-xlsx"), MARCH)

    book = load_workbook(io.BytesIO(response.content))
    assert book.sheetnames == [_el("Turnover"), _el("Receipts and months")]
    rows = list(book.worksheets[1].iter_rows(values_only=True))
    # Headings, a total per list, and the one parcel.
    assert len(rows) == 1 + len(Edge) + 1
    assert rows[2] == (
        _label(Edge.EARLIER_RECEIPT),
        str(receipt.order_id),
        receipt.invoice_number,
        str(receipt.mydata_mark),
        "2026-02-27",
        "2026-03-02",
        None,
        100,
        24,
        124,
    )
    assert book.worksheets[1]["J3"].number_format == "#,##0.00"


def test_the_page_cuts_a_long_list_and_the_export_does_not(client, monkeypatch):
    monkeypatch.setattr(turnover_receipts, "MAX_PAGE_ROWS", 1)
    for _ in range(2):
        _receipt(_sale())

    page = client.get(reverse("admin:turnover"), FEBRUARY)
    text = client.get(reverse("admin:turnover-receipts-csv"), FEBRUARY)

    [listed] = page.context["receipts"]["lists"]
    assert listed["cut_at"] == 1
    [_row, total] = listed["table"]["rows"]
    with translation.override("el"):
        assert _cells(total)[-1] == money(D("248"))
    assert len(_csv(text)) == 1 + 2 + len(Edge)
