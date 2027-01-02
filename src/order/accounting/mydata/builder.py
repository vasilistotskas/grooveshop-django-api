"""Build the ``InvoicesDoc`` XML payload for a retail document.

Three documents are issued, all over the ERP ``SendInvoices`` channel:

* ``invoiceType=11.1`` (Α.Λ.Π. — retail receipt), from an
  :class:`~order.models.invoice.Invoice`, one line per order item plus
  shipping and fees (``order.accounting.taxation``);
* ``invoiceType=11.4`` (retail credit document), from a
  :class:`~order.models.retail_credit.RetailCredit`, one line per VAT rate
  of what is credited. AADE forbids ``correlatedInvoices`` on this type
  (error 205, live-confirmed), so the payload carries no link to the
  receipt; ``specialInvoiceCategory`` 13 ("Δυσχέρεια Συσχέτισης", valid
  for 11.4) is optional in the schema and is not sent;
* ``invoiceType=10.2`` (quantity receipt), from a
  :class:`~order.models.return_receipt.ReturnReceipt`, one line per good of
  a parcel that came back undelivered, with no value
  (:func:`build_return_xml`).

Invoices (1.1) and credit invoices (5.1) are not built here: AADE decision
Α.1128/2025 art. 1(2) takes them off the ERP channel (see
``order.accounting.mydata.types``).

The receipt of an order that moves through a carrier also carries its
movement indication (``order.accounting.movement``): ``dispatchDate``,
``movePurpose``, ``otherDeliveryNoteHeader`` (loading and
delivery address) and ``isDeliveryNote`` in the header, and the quantity
and its unit for every good that moves: on its money line, or on a line
of its own with no value (``_receipt_lines``). Shipping and the payment
fee are no goods, so their lines carry none.

Element ordering inside ``<invoice>`` is fixed by AADE's schema:
``issuer, counterpart, paymentMethods, invoiceHeader, invoiceDetails,
taxesTotals, invoiceSummary`` — see the notes at each element for what the
live API enforces. Wrong order triggers error 101 (XML syntax / schema).
A retail document carries no ``counterpart``.

Decimal handling follows AADE rules: **2 decimal places, ROUND_HALF_UP,
and summary totals MUST equal the sum of the rounded line values**
(errors 203 / 207–210 otherwise). We therefore accumulate the
rounded per-line totals as we emit them, and derive the summary
from those sums — never from the pre-computed bucket aggregates,
which can drift by a cent on multi-item mixed-VAT orders.

Greek text is emitted as native UTF-8 — do NOT HTML-escape (double
encoding triggers schema rejection).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

from django.utils.translation import gettext as _
from django.utils.translation import override

from core import store_settings
from core.utils.i18n import store_language
from order.accounting.movement import (
    MovementParty,
    ReceiptMovement,
    xml_character,
)
from order.accounting.mydata.types import (
    CLASSIFICATION_CATEGORY_GOODS_SALES,
    CLASSIFICATION_CATEGORY_MOVEMENT,
    CLASSIFICATION_TYPE_RETAIL_GOODS,
    COUNTERPART_WITHOUT_VAT_NUMBER,
    INVOICE_TYPE_RETAIL_CREDIT,
    INVOICE_TYPE_RETAIL_RECEIPT,
    INVOICE_TYPE_RETURN_RECEIPT,
    ITEM_CODE_MAX_LENGTH,
    ITEM_DESCRIPTION_MAX_LENGTH,
    MEASUREMENT_UNIT_PIECES,
    MOVE_PURPOSE_SALE,
    PAYMENT_METHOD_CASH,
    PAYMENT_METHOD_POS_CARD,
    PAYMENT_METHOD_WEB_BANKING,
    RECEIVING_NOTE_PURPOSE_NOT_DELIVERED,
    TRANSMISSION_FAILURE_ERP_CONNECTION_LOST,
    VAT_CATEGORY_0,
    VAT_CATEGORY_3,
    VAT_CATEGORY_4,
    VAT_CATEGORY_6,
    VAT_CATEGORY_9,
    VAT_CATEGORY_13,
    VAT_CATEGORY_17,
    VAT_CATEGORY_24,
    VAT_CATEGORY_NONE,
    VAT_EXEMPTION_NO_VAT_ARTICLES,
)
from order.accounting.mydata.uid import build_uid
from order.accounting.taxation import ChargeKind, order_vat_lines
from order.enum.payment_transaction import PaymentTransactionKind
from order.models.invoice import MyDataStatus
from order.models.retail_credit import CreditReason
from order.payments.payment_ledger import (
    HELD_PAYMENT_STATUSES,
    PaymentLedger,
)
from order.payments.stored_value import StoredValues
from pay_way.enum.settlement import PaySettlement
from shipping.interfaces import PostalAddress
from vat.constants import MYDATA_SUPPORTED_VAT_RATES

# VAT rate → AADE ``vatCategory``. Strict whitelist per v1.0.10 annex
# 8.x; unknown rates are treated as a bug upstream (in master data)
# rather than silently remapped to 0% — that would trip error 217
# (missing vatExemptionCategory) downstream, which is a confusing
# way to learn you have bad VAT rows.
_VAT_CATEGORY_BY_RATE: dict[Decimal, int] = {
    Decimal(24): VAT_CATEGORY_24,
    Decimal(17): VAT_CATEGORY_17,
    Decimal(13): VAT_CATEGORY_13,
    Decimal(9): VAT_CATEGORY_9,
    Decimal(6): VAT_CATEGORY_6,
    Decimal(4): VAT_CATEGORY_4,  # Island discount 4% (classic)
    Decimal(3): VAT_CATEGORY_3,  # Law 5057/2023
    Decimal(0): VAT_CATEGORY_0,
}
# ``vat.constants.MYDATA_SUPPORTED_VAT_RATES`` mirrors these keys so the
# ``Vat`` model can reject an unmapped rate at save time (``order``
# cannot be imported from ``vat`` — see that module's docstring for
# why). This assertion is the tripwire that keeps the two from ever
# silently drifting apart: editing one without the other now fails
# at import time instead of at invoice-submission time.
assert set(_VAT_CATEGORY_BY_RATE) == MYDATA_SUPPORTED_VAT_RATES, (
    "_VAT_CATEGORY_BY_RATE and vat.constants.MYDATA_SUPPORTED_VAT_RATES "
    "have drifted apart — update both."
)
# Rates that are NOT taxed — these land in vatCategory=7 and need
# ``vatExemptionCategory`` per AADE error 217.
_ZERO_RATED = Decimal(0)


def _vat_category(rate: Decimal) -> int:
    """Map a numeric VAT rate to the AADE ``vatCategory`` integer.

    Raises ``ValueError`` on unknown rates so bad master data
    surfaces loudly in :func:`order.accounting.mydata.service.submit_document`
    rather than getting silently rewritten and rejected by AADE
    with a misleading error code."""
    try:
        return _VAT_CATEGORY_BY_RATE[rate]
    except KeyError as exc:
        raise ValueError(
            f"Unsupported VAT rate {rate}% for myDATA — add it to "
            "_VAT_CATEGORY_BY_RATE or fix the Vat row."
        ) from exc


def _money(value: Decimal) -> str:
    """Serialise a ``Decimal`` using AADE's 2dp ``ROUND_HALF_UP``."""
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _emit_detail(
    parent: Element,
    *,
    line_number: int,
    description: str | None,
    quantity: int | None,
    line_net: Decimal,
    line_vat: Decimal,
    rate: Decimal,
    classification_type: str,
    classification_category: str,
) -> None:
    """Append one fully-populated ``<invoiceDetails>`` row.

    Includes the mandatory ``<incomeClassification>`` per AADE error
    314 (every line needs a classification) and the
    ``<vatExemptionCategory>`` disambiguator required when
    ``vatCategory=7`` (error 217)."""
    row = SubElement(parent, "invoiceDetails")
    SubElement(row, "lineNumber").text = str(line_number)
    if description is not None:
        SubElement(row, "itemDescr").text = description[
            :ITEM_DESCRIPTION_MAX_LENGTH
        ]
    if quantity is not None:
        SubElement(row, "quantity").text = str(quantity)
        SubElement(row, "measurementUnit").text = str(MEASUREMENT_UNIT_PIECES)
    SubElement(row, "netValue").text = _money(line_net)
    SubElement(row, "vatCategory").text = str(_vat_category(rate))
    SubElement(row, "vatAmount").text = _money(line_vat)
    if rate == _ZERO_RATED:
        SubElement(row, "vatExemptionCategory").text = str(
            VAT_EXEMPTION_NO_VAT_ARTICLES
        )
    _emit_income_classification(
        row,
        amount=line_net,
        classification_type=classification_type,
        classification_category=classification_category,
    )


# AADE hosts the classification type + category + amount in a
# SEPARATE namespace from the invoice body — the "Classificaton"
# spelling (missing `i`) is the official URI per AADE's XSDs, verified
# via live dev response. Do NOT correct the typo.
_INCLS_NS = "https://www.aade.gr/myDATA/incomeClassificaton/v1.0"


def _emit_income_classification(
    parent: Element,
    *,
    amount: Decimal,
    classification_category: str,
    classification_type: str | None = None,
) -> None:
    """Append a ``<incomeClassification>`` block. Its inner elements
    live under ``_INCLS_NS`` per AADE's schema — the outer element
    itself stays in the invoice namespace.

    The ``type`` / ``category`` pair is invoiceType-specific; pass
    the correct values from :func:`_classification_pair_for`. A document
    without value has a category only.
    """
    cls = SubElement(parent, "incomeClassification")
    if classification_type is not None:
        SubElement(
            cls, f"{{{_INCLS_NS}}}classificationType"
        ).text = classification_type
    SubElement(
        cls, f"{{{_INCLS_NS}}}classificationCategory"
    ).text = classification_category
    SubElement(cls, f"{{{_INCLS_NS}}}amount").text = _money(amount)


@dataclass(frozen=True)
class BuiltInvoice:
    """Result of :func:`build_invoice_xml` — the bytes to transmit
    plus every identity field persisted on the ``Invoice`` row
    BEFORE the HTTP call so retries stay idempotent."""

    xml_bytes: bytes
    uid: str
    invoice_type: str
    series: str
    aa: int
    issue_date: date
    #: The receipt's movement indication, persisted with the identity
    #: fields (``Invoice.movement``); ``None`` for a document without one.
    movement: ReceiptMovement | None = None


#: The AADE payment type of every settlement but ``online``, which a charge
#: proves and ``placed_settlement`` does not: a migration gave it to each old
#: order whose pay way was deleted.
_OFFLINE_TYPES: dict[str, int] = {
    PaySettlement.COURIER_CASH: PAYMENT_METHOD_CASH,
    PaySettlement.CARRIER_TERMINAL: PAYMENT_METHOD_POS_CARD,
    PaySettlement.OFFLINE_TRANSFER: PAYMENT_METHOD_WEB_BANKING,
}


def _received_payment_type(order: Any, kind: str) -> int:
    """The type of one payment of *order*, which the ledger holds as *kind*.

    What was collected with the parcel is cash, or a card at the locker's
    machine: only the settlement tells the two apart.
    """
    if kind == PaymentTransactionKind.CHARGE:
        return PAYMENT_METHOD_POS_CARD
    if kind == PaymentTransactionKind.OFFLINE_COLLECTION:
        return PAYMENT_METHOD_WEB_BANKING
    pay_way = order.pay_way
    settlement = (
        order.placed_settlement
        if pay_way is None or pay_way.settlement == PaySettlement.ONLINE
        else pay_way.settlement
    )
    return (
        PAYMENT_METHOD_POS_CARD
        if settlement == PaySettlement.CARRIER_TERMINAL
        else PAYMENT_METHOD_CASH
    )


def _sale_payment_type(order: Any) -> int:
    """The type of what paid for the goods of *order*, gift cards aside.

    Its pay way says it, unless the order is paid and the ledger holds only a
    provider's charge. A charge of another amount, or one refunded in full,
    paid for no goods. Without a pay way the ledger says it, then the
    settlement the order was placed with. When nothing does, ``ValueError``
    refuses the document: a wrong type is never sent.
    """
    if order.sale_restored_at is not None:
        # The courier's cash put the sale back, whatever was to pay before.
        return _received_payment_type(
            order, PaymentTransactionKind.COD_COLLECTION
        )
    received = PaymentLedger.received_kinds(order)
    pay_way = order.pay_way
    if pay_way is None:
        for kind in (
            PaymentTransactionKind.COD_COLLECTION,
            PaymentTransactionKind.OFFLINE_COLLECTION,
            PaymentTransactionKind.CHARGE,
        ):
            if kind in received:
                return _received_payment_type(order, kind)
        payment_type = _OFFLINE_TYPES.get(order.placed_settlement)
    elif pay_way.settlement == PaySettlement.ONLINE or (
        received == {PaymentTransactionKind.CHARGE}
        and order.payment_status in HELD_PAYMENT_STATUSES
    ):
        return PAYMENT_METHOD_POS_CARD
    else:
        payment_type = _OFFLINE_TYPES.get(pay_way.settlement)
    if payment_type is None:
        with override(store_language()):
            raise ValueError(
                _(
                    "Nothing on this order says how it was paid. Choose its "
                    "payment method on the order's page, then send the "
                    "document to myDATA again."
                )
            )
    return payment_type


def _gift_card_payment_type() -> int:
    """AADE payment code for gift-card-settled amounts.

    myDATA has no dedicated voucher code, so the mapping is the
    merchant's accountant's call — configurable via the
    ``MYDATA_GIFT_CARD_PAYMENT_TYPE`` extra setting (default 3 =
    Μετρητά; 5 = Επί πιστώσει is the usual alternative). Invalid
    values fall back to Cash rather than producing a schema error.
    """

    try:
        value = int(
            store_settings.store_setting("MYDATA_GIFT_CARD_PAYMENT_TYPE")
        )
    except TypeError, ValueError:
        value = PAYMENT_METHOD_CASH
    if value not in {1, 2, 3, 4, 5, 6, 7}:
        value = PAYMENT_METHOD_CASH
    return value


def _gift_at_issue(invoice: Any) -> Decimal:
    """The same cut as the receipt total, even on a later send."""
    order = invoice.order
    stored = StoredValues.stored_value(order, before=invoice.created_at)
    return order.gift_card_amount.amount - stored.gift_card_returned


def _payment_rows(invoice: Any) -> list[tuple[int, Decimal]]:
    """A gift card pays for goods without reducing their taxable value."""
    return _split_payment_rows(invoice, _gift_at_issue(invoice))


def _split_payment_rows(
    document: Any, gift_amount: Decimal
) -> list[tuple[int, Decimal]]:
    """One row per payment source, adding up to the document's gross."""
    total = Decimal(document.total.amount)
    gift_amount = max(Decimal(0), min(gift_amount, total))
    rows: list[tuple[int, Decimal]] = []
    if gift_amount > 0:
        rows.append((_gift_card_payment_type(), gift_amount))
    remainder = total - gift_amount
    if remainder > 0 or not rows:
        rows.append((_sale_payment_type(document.order), remainder))
    return rows


@dataclass(frozen=True)
class _Line:
    """One ``invoiceDetails`` row: a rate and its net and VAT, to the cent,
    and for goods the quantity sold."""

    rate: Decimal
    net: Decimal
    vat: Decimal
    quantity: int | None = None
    #: What the line is (``itemDescr``), which a receipt with movement
    #: states on every line.
    description: str = ""

    @property
    def gross(self) -> Decimal:
        return self.net + self.vat


def _receipt_lines(
    invoice: Any, movement: ReceiptMovement | None = None
) -> list[_Line]:
    """The receipt's lines — the PDF's lines, one rule for both documents
    (``order.accounting.taxation``): goods at the rate snapshotted on each item, then
    shipping and the payment-method fee at the rate(s) of the goods they
    travel with. Order-level discounts are already allocated across the
    goods; gift-card amounts are payment and never reduce a taxable
    value.

    A receipt with movement declares every good that moves with its
    quantity (``ReceiptMovement.goods``): on the good's own money line
    when it has one, otherwise on a line of its own with no value, which
    changes no total. That is a free gift, and every good of a receipt
    netted by an earlier refund, whose money lines are one per rate."""
    lines, priced = _money_lines(invoice, movement)
    if movement is None:
        return lines
    names = dict(invoice.order.items.values_list("pk", "product_name"))
    return lines + [
        _Line(
            rate=good.rate,
            net=Decimal(0),
            vat=Decimal(0),
            quantity=good.quantity,
            description=names.get(good.item, ""),
        )
        for good in movement.goods
        if good.item not in priced
    ]


def _money_lines(
    invoice: Any, movement: ReceiptMovement | None
) -> tuple[list[_Line], set[int]]:
    """The receipt's lines with value, and the order lines among them that
    state the quantity that moves."""
    quantities = (
        {good.item: good.quantity for good in movement.goods}
        if movement is not None
        else {}
    )
    vat_lines = order_vat_lines(invoice.order)
    names = (
        dict(invoice.order.items.values_list("pk", "product_name"))
        if movement is not None
        else {}
    )
    lines = [
        _Line(
            rate=line.rate,
            net=line.net,
            vat=line.vat,
            quantity=quantities.get(line.item_pk)
            if line.kind == ChargeKind.GOODS and line.item_pk is not None
            else None,
            description=names.get(line.item_pk, "")
            if line.kind == ChargeKind.GOODS
            else str(ChargeKind(line.kind).label),
        )
        for line in vat_lines
    ]
    if sum((line.gross for line in lines), Decimal(0)) == Decimal(
        invoice.total.amount
    ):
        return lines, {
            line.item_pk
            for line in vat_lines
            if line.kind == ChargeKind.GOODS and line.item_pk in quantities
        }
    # A receipt issued net of money refunded before it (``order.accounting.invoicing``)
    # is documented by the breakdown frozen on its row, one line per rate:
    # the order's own lines would add up to the sale it no longer is. Such
    # a line mixes goods with shipping, so it states no quantity.
    return [
        _Line(
            rate=Decimal(row["rate"]),
            net=Decimal(row["subtotal"]),
            vat=Decimal(row["vat"]),
            description=_("Goods and charges at %(rate)s%% VAT")
            % {"rate": row["rate"]},
        )
        for row in invoice.vat_breakdown
    ], set()


def _credit_lines(credit: Any) -> list[_Line]:
    """The credit document's lines: the VAT breakdown frozen on the row when
    it was issued (``order.accounting.credit_documents``), so a retry sends exactly
    what the first attempt did."""
    return [
        _Line(
            rate=Decimal(row["rate"]),
            net=Decimal(row["subtotal"]),
            vat=Decimal(row["vat"]),
        )
        for row in credit.vat_breakdown
    ]


def _credit_payment_rows(credit: Any) -> list[tuple[int, Decimal]]:
    """A credit for money that went back follows the payment it went back
    from. A closing settlement credits what is left of the receipt after the
    individual credits.
    """
    total = Decimal(credit.total.amount)
    if credit.refund_attempt_id is not None:
        # Stored-value attempts credit only the gift card. Points were
        # a discount and never appeared in the receipt's payments.
        return [(_gift_card_payment_type(), total)]
    if credit.reason != CreditReason.SETTLEMENT:
        # Exactly one of the two is set (``credit_source_matches_reason``).
        payment = (credit.refund or credit.chargeback).charge
        return [(_received_payment_type(credit.order, payment.kind), total)]

    gift = _gift_at_issue(credit.invoice)
    if gift and total < credit.invoice.total.amount:
        # A provider refund leaves the gift share intact. Only credits
        # for stored-value attempts have already accounted for any of it.
        credited = credit.invoice.credits.filter(
            refund_attempt__isnull=False
        ).exclude(mydata_status=MyDataStatus.CANCELED)
        gift -= sum(row.total.amount for row in credited)
    return _split_payment_rows(credit, gift)


def build_receipt_xml(
    invoice: Any,
    *,
    issuer_vat: str,
    issuer_country: str,
    branch: int,
    series_prefix: str,
    movement: ReceiptMovement | None = None,
) -> BuiltInvoice:
    """The ``InvoicesDoc`` for an order's retail receipt (11.1).

    Caller is responsible for passing the resolved seller identity —
    we don't read ``invoice.seller_snapshot`` here so this function
    stays testable without spinning up the full settings stack.

    :param invoice: Persisted ``Invoice`` row.
    :param issuer_vat: Seller ΑΦΜ (no country prefix).
    :param issuer_country: ISO 3166-1 alpha-2 country code (``GR``).
    :param branch: AADE branch number — 0 for main branch.
    :param series_prefix: Configured series prefix; combined with the
        document year to form ``series``.
    :param movement: The movement indication of a receipt whose order
        moves through a carrier (``order.accounting.movement``).
    """
    return _build(
        invoice,
        invoice_type=INVOICE_TYPE_RETAIL_RECEIPT,
        lines=_receipt_lines(invoice, movement),
        payment_rows=_payment_rows(invoice),
        issuer_vat=issuer_vat,
        issuer_country=issuer_country,
        branch=branch,
        series_prefix=series_prefix,
        movement=movement,
    )


def build_credit_xml(
    credit: Any,
    *,
    issuer_vat: str,
    issuer_country: str,
    branch: int,
    series_prefix: str,
) -> BuiltInvoice:
    """The ``InvoicesDoc`` for a retail credit document (11.4).

    No ``correlatedInvoices``: AADE answers 205 to one on this type. The
    receipt it credits is known to us only (``RetailCredit.invoice``).
    """
    return _build(
        credit,
        invoice_type=INVOICE_TYPE_RETAIL_CREDIT,
        lines=_credit_lines(credit),
        payment_rows=_credit_payment_rows(credit),
        issuer_vat=issuer_vat,
        issuer_country=issuer_country,
        branch=branch,
        series_prefix=series_prefix,
    )


def build_return_xml(
    receipt: Any,
    *,
    issue_date: date,
    issuer_vat: str,
    issuer_country: str,
    branch: int,
    series_prefix: str,
) -> BuiltInvoice:
    """The ``InvoicesDoc`` for the return receipt (10.2) of a parcel that
    came back undelivered: the goods its retail receipt declared, with
    quantities and no value. *issue_date* is the day it is sent, or the one
    it was sent with (``service.return_issue_date``).

    What the type takes is Table 6 of Α.1123/2024 Annex ΙΙ §14.1 (as replaced
    by Α.1233/2026) and the myDATA REST API v2.0.2:

    * the receipt is named in ``multipleConnectedMarks`` (column 47). A 10.2
      takes no ``correlatedInvoices`` (column 43 is "-" for it; the
      one-to-one link is the 10.1's, §15.1.1);
    * ``receivingNotePurpose`` 6 is mandatory (§5.3, note 20);
    * no ``movePurpose`` and no loading or delivery address, though the
      table has them (columns 18, 17 and 27): AADE refuses both on this type
      (error 205, its sandbox, 2026-12-23);
    * no dispatch date or time, ``isDeliveryNote`` or
      ``nonObligatedRecipient`` (all "-"), and none of the value columns,
      so no currency and no payment method;
    * every line is worth nothing, in VAT category 8 and classification
      category 3 with no E3 type (§11.2).

    The goods and the parties are the receipt's as AADE holds them
    (``Invoice.movement``). The quantities are the ones the receipt declared,
    whatever was refunded since: the whole parcel came back.
    """
    invoice = receipt.invoice
    movement = ReceiptMovement.from_json(invoice.movement)
    identity = _identity(
        receipt,
        issue_date=issue_date,
        invoice_type=INVOICE_TYPE_RETURN_RECEIPT,
        issuer_vat=issuer_vat,
        branch=branch,
        series_prefix=series_prefix,
    )
    root, invoice_el = _document()
    _emit_parties(
        invoice_el,
        movement,
        issuer_vat=issuer_vat,
        issuer_country=issuer_country,
        branch=branch,
    )
    header = _emit_header(invoice_el, identity)
    SubElement(header, "multipleConnectedMarks").text = str(invoice.mydata_mark)
    SubElement(header, "receivingNotePurpose").text = str(
        RECEIVING_NOTE_PURPOSE_NOT_DELIVERED
    )

    goods = {
        item.pk: item
        for item in invoice.order.items.filter(
            pk__in=[good.item for good in movement.goods]
        )
    }
    nothing = Decimal(0)
    for line_number, good in enumerate(movement.goods, start=1):
        item = goods[good.item]
        row = SubElement(invoice_el, "invoiceDetails")
        SubElement(row, "lineNumber").text = str(line_number)
        if item.sku:
            SubElement(row, "itemCode").text = item.sku[:ITEM_CODE_MAX_LENGTH]
        SubElement(row, "itemDescr").text = item.product_name[
            :ITEM_DESCRIPTION_MAX_LENGTH
        ]
        SubElement(row, "quantity").text = str(good.quantity)
        SubElement(row, "measurementUnit").text = str(MEASUREMENT_UNIT_PIECES)
        SubElement(row, "netValue").text = _money(nothing)
        SubElement(row, "vatCategory").text = str(VAT_CATEGORY_NONE)
        SubElement(row, "vatAmount").text = _money(nothing)
        _emit_income_classification(
            row,
            amount=nothing,
            classification_category=CLASSIFICATION_CATEGORY_MOVEMENT,
        )

    summary = _emit_summary(invoice_el, net=nothing, vat=nothing, gross=nothing)
    _emit_income_classification(
        summary,
        amount=nothing,
        classification_category=CLASSIFICATION_CATEGORY_MOVEMENT,
    )
    return BuiltInvoice(xml_bytes=_serialise(root), **asdict(identity))


@dataclass(frozen=True)
class _Identity:
    """What AADE identifies a document by, and the uid it gives."""

    uid: str
    invoice_type: str
    series: str
    aa: int
    issue_date: date


def _identity(
    document: Any,
    *,
    issue_date: date,
    invoice_type: str,
    issuer_vat: str,
    branch: int,
    series_prefix: str,
) -> _Identity:
    # Reuse the persisted ``mydata_series`` on a resubmission (mirrors the
    # ``mydata_aa`` reuse below). Recomputing it from the live
    # ``series_prefix`` would change the ``uid`` if the prefix config was
    # edited between the first submission and a retry, defeating AADE's 228
    # duplicate-uid dedup. NOTE: ``branch`` also feeds the uid and is not
    # persisted, so it must not change between submit and resubmit.
    # The series is of the year the row was numbered in (its own date until
    # its first send), never of *issue_date*: a return receipt numbered in
    # December and first sent in January would take a number of the new year.
    series = (
        document.mydata_series or f"{series_prefix}-{document.issue_date.year}"
    )
    # ``aa`` is the per-year sequential integer its counter owns, baked into
    # the document number; reuse ``mydata_aa`` once pre-allocated.
    aa = document.mydata_aa or _derive_aa_from_document_number(
        document.document_number
    )
    return _Identity(
        uid=build_uid(
            issuer_vat=issuer_vat,
            issue_date=issue_date,
            branch=branch,
            invoice_type=invoice_type,
            series=series,
            aa=aa,
        ),
        invoice_type=invoice_type,
        series=series,
        aa=aa,
        issue_date=issue_date,
    )


def _document() -> tuple[Element, Element]:
    """An empty ``InvoicesDoc`` and its one ``invoice``."""
    # The official AADE namespace is MANDATORY — without it the
    # server can't match any element against the XSD and returns
    # error 101 for every tag.
    root = Element(
        "InvoicesDoc",
        {"xmlns": "http://www.aade.gr/myDATA/invoice/v1.0"},
    )
    return root, SubElement(root, "invoice")


def _emit_parties(
    invoice_el: Element,
    movement: ReceiptMovement | None,
    *,
    issuer_vat: str,
    issuer_country: str,
    branch: int,
) -> None:
    """The issuer, and on a movement document its name and address and the
    buyer as the counterpart."""
    issuer = SubElement(invoice_el, "issuer")
    SubElement(issuer, "vatNumber").text = issuer_vat
    SubElement(issuer, "country").text = issuer_country
    SubElement(issuer, "branch").text = str(branch)
    if movement is None:
        return
    _emit_party_details(issuer, movement.issuer)
    counterpart = SubElement(invoice_el, "counterpart")
    SubElement(counterpart, "vatNumber").text = COUNTERPART_WITHOUT_VAT_NUMBER
    SubElement(counterpart, "country").text = movement.recipient.country
    SubElement(counterpart, "branch").text = "0"
    _emit_party_details(counterpart, movement.recipient)


def _emit_header(invoice_el: Element, identity: _Identity) -> Element:
    """The ``invoiceHeader`` up to its type; the caller appends the rest."""
    header = SubElement(invoice_el, "invoiceHeader")
    SubElement(header, "series").text = identity.series
    SubElement(header, "aa").text = str(identity.aa)
    SubElement(header, "issueDate").text = identity.issue_date.isoformat()
    SubElement(header, "invoiceType").text = identity.invoice_type
    return header


def _emit_summary(
    invoice_el: Element, *, net: Decimal, vat: Decimal, gross: Decimal
) -> Element:
    """The ``invoiceSummary`` totals; the caller appends the
    classifications."""
    summary = SubElement(invoice_el, "invoiceSummary")
    SubElement(summary, "totalNetValue").text = _money(net)
    SubElement(summary, "totalVatAmount").text = _money(vat)
    SubElement(summary, "totalWithheldAmount").text = "0.00"
    SubElement(summary, "totalFeesAmount").text = "0.00"
    SubElement(summary, "totalStampDutyAmount").text = "0.00"
    SubElement(summary, "totalOtherTaxesAmount").text = "0.00"
    SubElement(summary, "totalDeductionsAmount").text = "0.00"
    SubElement(summary, "totalGrossValue").text = _money(gross)
    return summary


def _build(
    document: Any,
    *,
    invoice_type: str,
    lines: list[_Line],
    payment_rows: list[tuple[int, Decimal]],
    issuer_vat: str,
    issuer_country: str,
    branch: int,
    series_prefix: str,
    movement: ReceiptMovement | None = None,
) -> BuiltInvoice:
    identity = _identity(
        document,
        issue_date=document.issue_date,
        invoice_type=invoice_type,
        issuer_vat=issuer_vat,
        branch=branch,
        series_prefix=series_prefix,
    )
    root, invoice_el = _document()

    # A receipt issued while myDATA could not be reached carries AADE's
    # loss-of-connection indication; it precedes ``issuer`` in the schema.
    if getattr(document, "transmission_failed_at", None) is not None:
        SubElement(invoice_el, "transmissionFailure").text = str(
            TRANSMISSION_FAILURE_ERP_CONNECTION_LOST
        )

    _emit_parties(
        invoice_el,
        movement,
        issuer_vat=issuer_vat,
        issuer_country=issuer_country,
        branch=branch,
    )

    # Actual XSD sequence (verified via live AADE dev response): the
    # PDF field-list table orders things differently to the XSD, so
    # don't be fooled by docs — ``invoiceHeader`` must come BEFORE
    # ``paymentMethods`` (error 101 otherwise).
    header = _emit_header(invoice_el, identity)
    SubElement(header, "currency").text = document.currency or "EUR"
    if movement is not None:
        _emit_movement(header, movement)

    # One row per settlement source; amounts MUST sum to totalGrossValue.
    pm_container = SubElement(invoice_el, "paymentMethods")
    for payment_type, payment_amount in payment_rows:
        pm_row = SubElement(pm_container, "paymentMethodDetails")
        SubElement(pm_row, "type").text = str(payment_type)
        SubElement(pm_row, "amount").text = _money(payment_amount)

    # Accumulate the rounded per-line totals so the summary numbers we emit
    # exactly match the sum of the lines the server sees (errors 203 /
    # 207-210).
    summed_net = Decimal(0)
    summed_vat = Decimal(0)
    summed_gross = Decimal(0)
    classification_totals: dict[tuple[str, str], Decimal] = defaultdict(
        lambda: Decimal(0)
    )
    cls_type = CLASSIFICATION_TYPE_RETAIL_GOODS
    cls_category = CLASSIFICATION_CATEGORY_GOODS_SALES

    for line_number, line in enumerate(lines, start=1):
        _emit_detail(
            invoice_el,
            line_number=line_number,
            description=line.description if movement is not None else None,
            quantity=line.quantity if movement is not None else None,
            line_net=line.net,
            line_vat=line.vat,
            rate=line.rate,
            classification_type=cls_type,
            classification_category=cls_category,
        )
        summed_net += line.net
        summed_vat += line.vat
        summed_gross += line.gross
        classification_totals[(cls_type, cls_category)] += line.net

    # (taxesTotals is omitted: only non-VAT document-level taxes populate
    # it. Leaving it out means AADE derives document-level tax totals from
    # the per-line columns.)
    summary = _emit_summary(
        invoice_el, net=summed_net, vat=summed_vat, gross=summed_gross
    )
    # The aggregate classification block mirrors the sums of the per-line
    # entries by (classificationType, classificationCategory).
    for (type_code, category_code), amount in classification_totals.items():
        _emit_income_classification(
            summary,
            amount=amount,
            classification_type=type_code,
            classification_category=category_code,
        )

    return BuiltInvoice(
        xml_bytes=_serialise(root), movement=movement, **asdict(identity)
    )


def _emit_movement(header: Element, movement: ReceiptMovement) -> None:
    """The header's movement indication, in the schema's order:
    ``dispatchDate`` and ``movePurpose`` after ``currency``, then
    ``otherDeliveryNoteHeader`` and ``isDeliveryNote``
    (``InvoiceHeaderType``, v2.0.2). No ``dispatchTime``: optional in
    phase A of AADE's annex, and when the courier collects the parcel is
    not known when the receipt is issued."""
    SubElement(header, "dispatchDate").text = movement.dispatch_date.isoformat()
    SubElement(header, "movePurpose").text = str(MOVE_PURPOSE_SALE)
    other = SubElement(header, "otherDeliveryNoteHeader")
    _emit_address(other, "loadingAddress", movement.loading)
    _emit_address(other, "deliveryAddress", movement.delivery)
    SubElement(header, "isDeliveryNote").text = "true"
    # A consumer takes no part in the digital movement process.
    SubElement(header, "nonObligatedRecipient").text = "true"


def _emit_party_details(party_el: Element, party: MovementParty) -> None:
    """The ``name`` and ``address`` of a ``PartyType``, after its
    ``branch``."""
    SubElement(party_el, "name").text = party.name
    _emit_address(party_el, "address", party.address)


def _emit_address(parent: Element, tag: str, address: PostalAddress) -> None:
    """An ``AddressType``: street and number when known, the postcode
    without spaces, the city. The street and the city are within AADE's
    length already (``movement._within_aade_limits``, applied where the
    block is built, so the registered PDF prints the same)."""
    element = SubElement(parent, tag)
    if address.street:
        SubElement(element, "street").text = address.street
    if address.street_number:
        SubElement(element, "number").text = address.street_number
    SubElement(element, "postalCode").text = "".join(
        address.postal_code.split()
    )
    SubElement(element, "city").text = address.city


def _serialise(root: Element) -> bytes:
    """The document as AADE receives it, every text without the characters
    XML 1.0 cannot carry. ElementTree writes them as they are, and a
    product name, a buyer's name or address can hold one (a control
    character pasted in); a line keeps its name from the order, so the
    text is cleaned here, where every document is written, never at its
    source."""
    for element in root.iter():
        if element.text:
            element.text = "".join(
                character
                for character in element.text
                if xml_character(character)
            )
    return tostring(root, encoding="utf-8", xml_declaration=True)


def _derive_aa_from_document_number(number: str) -> int:
    """Extract the integer ``aa`` from ``INV-YYYY-NNNNNN`` (or the credit
    ``CRD-YYYY-NNNNNN``, the return receipt ``RET-YYYY-NNNNNN``).

    The counter stores it as a plain int; the document number is the
    display form. Raises ``ValueError`` on malformed input: a bug, not a
    recoverable situation.
    """
    tail = number.rsplit("-", 1)[-1]
    return int(tail)
