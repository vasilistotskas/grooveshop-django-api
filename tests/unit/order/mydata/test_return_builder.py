"""The return receipt (10.2) of a parcel that came back undelivered, as AADE
receives it (#1103).

What the type takes is Table 6 of Α.1123/2024 Annex ΙΙ §14.1 (as replaced by
Α.1233/2026) and the myDATA REST API v2.0.2: the receipt is linked through
``multipleConnectedMarks`` (a 10.2 takes no ``correlatedInvoices``), purpose
6 is mandatory, and no line has a value. AADE's sandbox refused a move purpose
and the two addresses on the type (2026-12-23), so it states neither.
"""

from __future__ import annotations

from datetime import date
from xml.etree.ElementTree import fromstring

import pytest
from xmlschema import XMLSchemaValidationError

from order.accounting.mydata.builder import build_return_xml
from order.accounting.mydata.delivery_return import build_delivery_return_xml
from order.accounting.mydata.uid import build_uid
from order.accounting.mydata.validator import (
    validate_delivery_return,
    validate_invoice_doc,
)
from order.models import ReturnReceipt
from tests.unit.order.mydata.test_builder_movement import _moving, _receipt
from tests.utils.mydata import AADE_NS

pytestmark = pytest.mark.django_db

INCOME_NS = "{https://www.aade.gr/myDATA/incomeClassificaton/v1.0}"
RECEIPT_MARK = 400000000000747


def _return_receipt() -> ReturnReceipt:
    invoice = _receipt()
    invoice.movement = _moving(invoice).as_json()
    invoice.mydata_mark = RECEIPT_MARK
    invoice.save(update_fields=["movement", "mydata_mark"])
    return ReturnReceipt.objects.create(
        order=invoice.order, invoice=invoice, return_number="RET-2027-000012"
    )


def _build(receipt, *, issue_date: date | None = None):
    return build_return_xml(
        receipt,
        issue_date=issue_date or receipt.issue_date,
        issuer_vat="123456789",
        issuer_country="GR",
        branch=0,
        series_prefix="GRVR",
    )


def _invoice(built):
    return fromstring(built.xml_bytes).find(f"{AADE_NS}invoice")


def _tags(element) -> list[str]:
    return [child.tag.split("}", 1)[-1] for child in element]


def test_it_matches_aades_schema():
    validate_invoice_doc(_build(_return_receipt()).xml_bytes)


def test_the_schema_refuses_a_purpose_off_its_list():
    """The purpose is checked, so the test above says something about it."""
    xml = _build(_return_receipt()).xml_bytes.replace(
        b"<receivingNotePurpose>6<", b"<receivingNotePurpose>8<"
    )

    with pytest.raises(XMLSchemaValidationError):
        validate_invoice_doc(xml)


def test_the_header_names_the_receipt_and_why_the_goods_came_back():
    receipt = _return_receipt()
    built = _build(receipt)
    header = _invoice(built).find(f"{AADE_NS}invoiceHeader")

    assert _tags(header) == [
        "series",
        "aa",
        "issueDate",
        "invoiceType",
        "multipleConnectedMarks",
        "receivingNotePurpose",
    ]
    year = receipt.issue_date.year
    assert header.find(f"{AADE_NS}series").text == f"GRVR-{year}"
    assert header.find(f"{AADE_NS}aa").text == "12"
    assert header.find(f"{AADE_NS}invoiceType").text == "10.2"
    assert header.find(f"{AADE_NS}multipleConnectedMarks").text == str(
        RECEIPT_MARK
    )
    # Annex 8.24: 6 = «ΔΠΠ - ΜΗ/ΜΕΡΙΚΗ ΠΑΡΑΔΟΣΗ».
    assert header.find(f"{AADE_NS}receivingNotePurpose").text == "6"
    assert built.invoice_type == "10.2"
    assert built.movement is None


def test_one_numbered_last_year_keeps_the_series_of_its_number():
    """Numbered on 31 December and first sent in January: a number of the new
    year's series would be another return receipt's."""
    receipt = _return_receipt()
    receipt.issue_date = date(2027, 12, 31)

    built = _build(receipt, issue_date=date(2028, 1, 1))

    header = _invoice(built).find(f"{AADE_NS}invoiceHeader")
    assert header.findtext(f"{AADE_NS}series") == "GRVR-2027"
    assert header.findtext(f"{AADE_NS}issueDate") == "2028-01-01"
    assert built.issue_date == date(2028, 1, 1)
    assert built.uid == build_uid(
        issuer_vat="123456789",
        issue_date=date(2028, 1, 1),
        branch=0,
        invoice_type="10.2",
        series="GRVR-2027",
        aa=12,
    )


def test_the_parties_are_the_receipts():
    invoice = _invoice(_build(_return_receipt()))

    assert _tags(invoice) == [
        "issuer",
        "counterpart",
        "invoiceHeader",
        "invoiceDetails",
        "invoiceSummary",
    ]
    assert invoice.findtext(f"{AADE_NS}issuer/{AADE_NS}vatNumber") == (
        "123456789"
    )
    assert invoice.findtext(f"{AADE_NS}counterpart/{AADE_NS}vatNumber") == (
        "000000000"
    )
    assert invoice.findtext(f"{AADE_NS}counterpart/{AADE_NS}name") == (
        "Μαρία Παπαδοπούλου"
    )


def test_each_good_states_its_quantity_and_no_value():
    receipt = _return_receipt()
    item = receipt.order.items.get()
    invoice = _invoice(_build(receipt))
    [line] = invoice.findall(f"{AADE_NS}invoiceDetails")

    assert {
        tag: line.findtext(f"{AADE_NS}{tag}")
        for tag in _tags(line)
        if tag != "incomeClassification"
    } == {
        "lineNumber": "1",
        "itemCode": item.sku,
        "itemDescr": item.product_name,
        "quantity": "3",
        "measurementUnit": "1",
        "netValue": "0.00",
        "vatCategory": "8",
        "vatAmount": "0.00",
    }
    # Combinations v2.0.2, sheet 10.2: category3, with no E3 type.
    classification = line.find(f"{AADE_NS}incomeClassification")
    assert _tags(classification) == ["classificationCategory", "amount"]
    assert classification.findtext(f"{INCOME_NS}classificationCategory") == (
        "category3"
    )
    summary = invoice.find(f"{AADE_NS}invoiceSummary")
    assert summary.findtext(f"{AADE_NS}totalGrossValue") == "0.00"


def test_units_refunded_since_the_receipt_still_came_back():
    """A refund takes money off, not goods out of the parcel: the whole
    parcel is back."""
    receipt = _return_receipt()
    receipt.order.items.update(refunded_quantity=2)

    [line] = _invoice(_build(receipt)).findall(f"{AADE_NS}invoiceDetails")

    assert line.findtext(f"{AADE_NS}quantity") == "3"


def test_the_request_that_closes_the_movement_matches_aades_schema():
    xml = build_delivery_return_xml("https://mydatapi.aade.gr/qr?a=1&b=2")

    validate_delivery_return(xml)
    root = fromstring(xml)
    assert root.tag == "ConfirmDeliveryReturnRequest"
    assert root.findtext("qrUrl") == "https://mydatapi.aade.gr/qr?a=1&b=2"


def test_a_request_without_a_qr_address_is_off_the_schema():
    with pytest.raises(XMLSchemaValidationError):
        validate_delivery_return(b"<ConfirmDeliveryReturnRequest/>")
