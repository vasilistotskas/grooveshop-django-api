"""Closing the movement of a parcel that came back undelivered
(``ConfirmDeliveryReturn``, DeliveryNote API v2.0.2, §3.2.7).

Only the issuer of the movement document may call it (error 829), and AADE
takes it only after the courier declared that the parcel was not delivered
("FailedDelivery"; a partial delivery or a rejection by the recipient too).
The movement then becomes "Completed". It names the document by its AADE QR
address alone, never by its MARK.

The call changes nothing on the document itself, so unlike a send it needs
no lookup after a lost answer: asked again, AADE answers that the movement
is completed already (error 826).
"""

from __future__ import annotations

from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

from order.accounting.mydata.client import MyDataClient
from order.accounting.mydata.config import MyDataConfig
from order.accounting.mydata.exceptions import (
    MyDataTransportError,
    MyDataValidationError,
)
from order.accounting.mydata.parser import ResponseRow, parse_response_doc
from order.accounting.mydata.types import ERROR_NO_QR
from order.accounting.mydata.validator import validate_delivery_return


def build_delivery_return_xml(qr_url: str) -> bytes:
    """The ``ConfirmDeliveryReturnRequest`` naming the movement document by
    *qr_url*. Its schema has no namespace, unlike ``InvoicesDoc``'s."""
    root = Element("ConfirmDeliveryReturnRequest")
    SubElement(root, "qrUrl").text = qr_url
    return tostring(root, encoding="utf-8", xml_declaration=True)


def confirm_delivery_return(invoice: Any, config: MyDataConfig) -> ResponseRow:
    """Declare to AADE that the parcel of *invoice* (a registered receipt
    with movement indication) is back, which closes its movement. Returns
    the answer, with its ``delivery_return_mark``.

    Raises ``MyDataTransportError`` when AADE did not answer,
    ``MyDataAuthError`` when it refused the store's credentials, and
    ``MyDataValidationError`` with AADE's code for every other answer, or
    with ``ERROR_NO_QR`` when the receipt's row holds no QR address to name
    it by (a MARK recovered from a listing that carried none).
    """
    if not invoice.mydata_qr_url:
        raise MyDataValidationError(
            f"receipt {invoice.document_number} has no myDATA QR address on "
            "record, and myDATA closes a movement only by it",
            code=ERROR_NO_QR,
        )
    payload = build_delivery_return_xml(invoice.mydata_qr_url)
    validate_delivery_return(payload)
    row = parse_response_doc(
        MyDataClient(config).confirm_delivery_return(payload)
    ).first()
    if row.is_success:
        return row
    first_error = row.errors[0] if row.errors else None
    code = first_error.code if first_error else ""
    message = first_error.message if first_error else row.status_code
    if row.status_code == "TechnicalError":
        raise MyDataTransportError(message, code=code)
    raise MyDataValidationError(message, code=code or row.status_code)
