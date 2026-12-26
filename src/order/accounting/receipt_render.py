"""The PDF of a retail document: the template context and the WeasyPrint
render of a receipt, and the render of a retail credit document.

WeasyPrint is imported lazily, so machines without cairo/pango can still
import this module for tests that mock :func:`render_pdf_bytes`.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from django.core.files.base import ContentFile
from django.template.loader import render_to_string
from django.utils.translation import override as translation_override

from core.pdf import render_html_pdf
from core.utils.i18n import get_order_language
from core.utils.qr import qr_svg
from order.accounting.movement import ReceiptMovement
from order.checkout.discounts import order_discount_total
from order.models.invoice import Invoice
from order.models.order import Order
from order.models.retail_credit import RetailCredit
from order.storefront_links import order_page_url
from pay_way.enum.pay_way import PayWayEnum
from tenant.legal_identity import country_name

logger = logging.getLogger(__name__)


def order_totals(
    order: Order, vat_breakdown: list[dict[str, Any]]
) -> dict[str, Decimal]:
    """Derive invoice totals from the VAT breakdown so rounding adds up.

    The breakdown already holds the shipping and fee shares at their VAT
    rates, so net + VAT is the whole document and equals myDATA's
    ``invoiceSummary``. ``shipping`` and ``payment_fee`` are the gross
    amounts charged, kept for the PDF's reference rows; like ``discount``
    they never enter the total arithmetic.
    """
    subtotal = sum(
        Decimal(row["subtotal"]) for row in vat_breakdown
    ) or Decimal(0)
    total_vat = sum(Decimal(row["vat"]) for row in vat_breakdown) or Decimal(0)
    return {
        "subtotal": subtotal,
        "total_vat": total_vat,
        "shipping": Decimal(order.shipping_price.amount),
        "payment_fee": Decimal(order.payment_method_fee.amount),
        "discount": order_discount_total(order),
        "total": subtotal + total_vat,
    }


def _pay_way_display(order: Order) -> str:
    """Human-readable payment method label for the invoice.

    Prefers ``PayWay.display_name`` — the resolved label, not the raw
    ``PayWayEnum`` key the column stores. Reading the column directly
    printed "Method: PAY_ON_DELIVERY" on a Greek tax document.

    Falls back to the order's snapshot key (the pay-way row can be
    deleted; the FK is ``SET_NULL``), then to ``Order.payment_method``
    (raw gateway code like ``stripe`` / ``viva_wallet`` / ``acs_cod``,
    written by the payment-confirmation handlers), then empty.
    """
    pay_way = getattr(order, "pay_way", None)
    if pay_way is not None:
        label = pay_way.display_name
        if label:
            return label

    snapshot = getattr(order, "pay_way_key", "") or ""
    if snapshot:
        try:
            return str(PayWayEnum(snapshot).label)
        except ValueError:
            return snapshot

    return order.payment_method or ""


def _verification_url(order: Order, *, language: str) -> str:
    """Public-facing order URL the QR code points at until AADE's own
    replaces it.

    The order's page for whoever holds the document
    (``order.storefront_links``): the account's page for an account
    holder's order on a store that signs its shoppers in, the order
    confirmation by uuid for a guest's and on a store without accounts.
    *language* is the one the invoice is rendered in.
    """
    return order_page_url(order, language=language)


def _seller(invoice: Invoice) -> dict[str, str]:
    """The seller as a document prints them: the receipt's snapshot, with a
    country code as the country's name in the document's language, like the
    buyer's."""
    snapshot = invoice.seller_snapshot
    return {
        **snapshot,
        "country": country_name(snapshot.get("country", "").strip()),
    }


def _vat_breakdown_for_render(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert the stored string-Decimal breakdown to Decimal for render.

    The invoice's persisted ``vat_breakdown`` uses strings so it
    round-trips through JSON storage losslessly. The template needs
    real numbers so ``floatformat`` / locale-aware output works.
    """
    converted: list[dict[str, Any]] = []
    for row in rows:
        converted.append(
            {
                "rate": Decimal(row["rate"]),
                "subtotal": Decimal(row["subtotal"]),
                "vat": Decimal(row["vat"]),
                "gross": Decimal(row["gross"]),
            }
        )
    return converted


def _render_items(order: Order) -> list[dict[str, Any]]:
    """Flatten order items into a render-friendly structure.

    Each row carries the exact numbers and labels the template needs. The
    name and SKU are the line's own snapshot (``OrderItem.product_name``,
    ``OrderItem.sku``), so renaming a product never rewrites a receipt
    already issued.
    """
    rows: list[dict[str, Any]] = []
    for item in order.items.all():
        rows.append(
            {
                "name": item.product_name,
                "sku": item.sku,
                "quantity": item.quantity,
                "unit_gross": Decimal(item.price.amount),
                "vat_rate": item.vat_rate,
                "line_total": Decimal(item.total_price.amount),
            }
        )
    return rows


def build_context(
    order: Order,
    invoice: Invoice,
    vat_breakdown: list[dict[str, Any]],
    totals: dict[str, Decimal],
    *,
    specimen: bool = False,
) -> dict[str, Any]:
    """Assemble the template context dict.

    Kept separate from the render call so tests can assert exact
    content without going through WeasyPrint.

    QR precedence: when the invoice has been registered with myDATA,
    the QR encodes the **AADE-returned** ``qr_url`` (the legally
    verifiable one that deep-links into the ΑΑΔΕ portal). Otherwise
    we fall back to our own order-tracking URL so the PDF still has
    a useful scan target pre-transmission.

    A *specimen* carries no QR at all: it is registered nowhere, so there
    is nothing a scan could verify.
    """
    movement = (
        ReceiptMovement.from_json(invoice.movement)
        if invoice.movement
        else None
    )
    qr_target_url = ""
    if not specimen:
        qr_target_url = invoice.mydata_qr_url or _verification_url(
            order, language=get_order_language(order)
        )
    return {
        "invoice": invoice,
        "document_number": invoice.invoice_number,
        "is_credit": False,
        "order": order,
        "items": _render_items(order),
        "seller": _seller(invoice),
        "buyer": invoice.buyer_snapshot,
        # Rendering context uses Decimals so ``floatformat`` stays
        # locale-aware; persisted JSON keeps the string form.
        "vat_breakdown": _vat_breakdown_for_render(vat_breakdown),
        "totals": totals,
        "currency": invoice.currency,
        "pay_way_name": _pay_way_display(order),
        "verification_url": qr_target_url,
        "qr_svg": qr_svg(qr_target_url) if qr_target_url else "",
        # Surfaced on the PDF when present so auditors / customers can
        # see the legal registration number next to the invoice number.
        "mydata_mark": invoice.mydata_mark,
        "specimen": specimen,
        # What the receipt was sent to myDATA with as its movement
        # indication, printed with the parcel's addresses and dispatch.
        "movement": movement,
        # The goods it declares moving, at the quantities it declares (the
        # units bought less those refunded), apart from the sale's lines.
        "movement_goods": _movement_goods(order, movement),
    }


def _movement_goods(
    order: Order, movement: ReceiptMovement | None
) -> list[dict[str, Any]]:
    """The goods *movement* declares, each named by its order line."""
    if movement is None:
        return []
    names = {
        item.pk: item.product_name
        for item in order.items.filter(
            pk__in=[good.item for good in movement.goods]
        )
    }
    return [
        {"name": names.get(good.item, ""), "quantity": good.quantity}
        for good in movement.goods
    ]


def render_pdf_bytes(context: dict[str, Any]) -> bytes:
    """Render ``invoices/invoice.html`` to PDF bytes via WeasyPrint.

    Imported lazily so importing this module doesn't hard-require the
    native GTK stack (WeasyPrint's dependency) — tests that mock the
    render step can therefore run on machines without cairo/pango.
    """

    html_string = render_to_string("invoices/invoice.html", context)
    return render_html_pdf(html_string, allow_fetches=True)


def render_credit_pdf(credit: RetailCredit) -> RetailCredit:
    """Render (or re-render) the PDF of a credit document and store it.

    The totals and the VAT table are the ones frozen on the row, the
    parties are the receipt's snapshots, and the QR carries AADE's own URL
    once the document is registered. Like :func:`generate_invoice` the
    render runs with no transaction open, and the stale file is removed
    first so the replacement lands at the same storage key.
    """
    order = credit.order
    invoice = credit.invoice
    language = get_order_language(order)
    qr_target_url = credit.mydata_qr_url or _verification_url(
        order, language=language
    )
    with translation_override(language):
        context = {
            "invoice": credit,
            "document_number": credit.credit_number,
            "is_credit": True,
            "credited_invoice": invoice,
            "order": order,
            "items": [],
            "seller": _seller(invoice),
            "buyer": invoice.buyer_snapshot,
            "vat_breakdown": _vat_breakdown_for_render(credit.vat_breakdown),
            "totals": {
                "subtotal": credit.subtotal.amount,
                "total_vat": credit.total_vat.amount,
                "total": credit.total.amount,
            },
            "currency": credit.currency,
            "pay_way_name": _pay_way_display(order),
            "verification_url": qr_target_url,
            "qr_svg": qr_svg(qr_target_url),
            "mydata_mark": credit.mydata_mark,
        }
        pdf_bytes = render_pdf_bytes(context)
    if credit.document_file:
        credit.document_file.delete(save=False)
    credit.document_file.save(
        f"{credit.credit_number}.pdf", ContentFile(pdf_bytes), save=False
    )
    credit.save(update_fields=["document_file"])
    logger.info(
        "Rendered credit document #%s for order %s (%s bytes)",
        credit.pk,
        order.id,
        len(pdf_bytes),
    )
    return credit
