"""Retail receipt generation service.

Given an :class:`Order`, this module renders the PDF of its retail receipt
(the platform's myDATA 11.1 document, issued when the order ships),
allocates an atomic sequential number via :class:`InvoiceCounter`, and
stores the result in private media. The customer-facing download goes
through ``OrderViewSet.invoice_download`` which streams the bytes via
Django auth — no raw storage URLs are ever exposed to clients. The PDF of
a retail credit document (11.4) is rendered here too
(:func:`render_credit_pdf`).

The platform issues no invoice (Τιμολόγιο): from 2.11.2026 AADE decision
Α.1128/2025 requires invoices to come from a licensed provider or AADE's
timologio app, so ``document_type=INVOICE`` orders never reach this
module (see ``order.accounting.mydata.types``).

The heavy lifting is split into small helpers so the unit tests can
pin ``_compute_vat_breakdown`` and ``_build_context`` without spinning
up WeasyPrint's native stack:

- :func:`generate_invoice` — idempotent entry point; returns the
  existing Invoice if one already exists for the order, and refuses
  (:class:`ReceiptNotIssuable`) an order the platform issues no receipt
  for.
- :func:`_compute_vat_breakdown` — aggregates the order's taxable lines
  (goods, shipping, payment fee; ``order.accounting.taxation``) by VAT rate so the
  invoice shows one row per rate band (24 %, 13 %, 6 %, 0 %).
- :func:`_build_context` — builds the template context dict.
- :func:`_render_pdf_bytes` — calls WeasyPrint; imported lazily so
  machines without cairo/pango (Windows dev) can still import this
  module for tests that mock the render step.

Seller metadata (company name, VAT ID / AFM, registration number,
address) is read from :class:`extra_settings.models.Setting` so ops
can change it without a migration. Missing settings fall back to
reasonable placeholders that make it obvious in dev — the field names
are documented in ``INVOICE_SELLER_SETTING_KEYS`` below.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.core.files.base import ContentFile
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import override as translation_override
lazy from weasyprint import HTML

from core.store_settings import store_settings
from core.utils.i18n import get_order_language
from core.utils.qr import qr_svg
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.credit_documents import credit_breakdown
from order.accounting.movement import ReceiptMovement, movement_receipts_on
from order.accounting.mydata.config import load_config as load_mydata_config
from order.accounting.taxation import breakdown_by_rate, order_vat_lines
from order.checkout.discounts import order_discount_total
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus
from order.models import CreditAllocation
from order.models.invoice import Invoice, InvoiceCounter, MyDataStatus
from order.models.order import Order
from order.models.retail_credit import RetailCredit
from order.storefront_links import order_page_url
from pay_way.enum.pay_way import PayWayEnum
from shipping.services import ShippingService
from tenant.membership import is_demo_store

logger = logging.getLogger(__name__)


# The seller's identity is not an invoicing concept — the same facts are
# published on the storefront under e-Commerce Directive art. 5 and
# N. 4919/2022 art. 22. One definition lives in ``tenant.legal_identity``
# so an invoice can never name a different seller than the site does.
from tenant.legal_identity import SELLER_SETTING_KEYS  # noqa: E402

INVOICE_SELLER_SETTING_KEYS = SELLER_SETTING_KEYS


#: Statuses from which a retail receipt may be issued: the goods are on
#: their way or were. ΕΛΠ art. 13(a) dates the receipt to "the delivery or
#: the start of the shipment", so SHIPPED is where it is issued; the later
#: ones are for an order whose receipt was missed.
RECEIPT_ISSUING_STATUSES = frozenset(
    {
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.COMPLETED,
        OrderStatus.RETURNED,
    }
)

#: Statuses in which an order's carrier shipment is created: a parcel that
#: moves through a carrier gets its receipt here, before the carrier takes
#: it (``order.tasks.fiscal.issue_receipt_for_pickup``).
PRE_SHIPMENT_STATUSES = frozenset({OrderStatus.PENDING, OrderStatus.PROCESSING})


def receipt_issuable(order: Order) -> bool:
    """True when the platform issues this order's retail receipt now: a
    receipt order (an invoice order never gets one) whose goods have
    shipped, or whose parcel waits for its carrier: a courier or locker
    sale's receipt is issued with movement indication before the movement
    starts (``order.accounting.movement``), once nothing is owed online and
    the order still ships (``Order.ships_nothing``: a full refund leaves it
    PROCESSING with a voucher that is not to leave), the store has set its
    dispatch point (``movement_receipts_on``) and the carrier has accepted
    the parcel
    (``ShippingService.carrier_holds_the_parcel``: ACS's voucher, BOX NOW's
    parcel). Neither a shipment row (ACS's is written at checkout, before
    the voucher is asked for) nor a tracking number typed on the order is
    that."""
    if order.document_type != OrderDocumentTypeEnum.RECEIPT.value:
        return False
    if order.status in RECEIPT_ISSUING_STATUSES:
        return True
    return (
        order.status in PRE_SHIPMENT_STATUSES
        and not order.awaits_online_payment
        and not order.ships_nothing
        and movement_receipts_on(order)
        and ShippingService.carrier_holds_the_parcel(order)
    )


def hold_receipt_for_cancel(order: Order) -> bool:
    """Set aside the receipt of an order canceled before its parcel left:
    it is to be canceled in myDATA, not credited.

    The receipt of a carrier order is issued when its voucher or parcel is
    created and is not handed to the customer before the parcel leaves
    (``Invoice.awaits_the_parcel``), so the sale and the movement it
    documents never happened and the document was never used: the case
    ``CancelInvoice`` is lawful for (Α.1138/2020 annex, «μη χρήση»). Only
    where the platform issues the store's receipts. Credits wait while it
    is set (``credit_documents.create_pending_credits``), and
    ``order.tasks.settle_canceled_receipt`` decides once the courier
    answered the cancel: canceled in myDATA, or released to the credit
    path when the courier may hold the parcel. Returns whether a receipt
    was set aside.

    Called by the one path that cancels an order
    (``OrderLifecycleService._cancel_order_locked``), in its transaction and under
    its lock on the order row, the lock every credit is created under: no
    credit can be created between the cancel and the hold. The receipt's
    email reads the hold when it runs (``Invoice.is_deliverable``).

    Set aside: a receipt not handed to the customer, that is one with
    movement indication, or one AADE has not registered (never sent, or
    refused: it is canceled once staff correct it and it is registered).
    Never one already canceled, nor one with a credit document (money
    returned before the pickup): that one was used, and the rest of it
    goes the credit path like any other refund.
    """
    if (
        order.shipped_at is not None
        or not ShippingService.moves_by_carrier(order)
        or not load_mydata_config().is_ready()
    ):
        return False
    now = timezone.now()
    return bool(
        Invoice.objects.filter(
            order_id=order.pk, cancel_requested_at__isnull=True
        )
        .exclude(mydata_status=MyDataStatus.CANCELED)
        # A plain receipt AADE registered was emailed at its MARK: used.
        .exclude(movement={}, mydata_mark__isnull=False)
        .exclude(
            pk__in=RetailCredit.objects.filter(order_id=order.pk).values(
                "invoice_id"
            )
        )
        .update(cancel_requested_at=now, updated_at=now)
    )


def specimen_available(order: Order) -> bool:
    """True when the order may show a specimen receipt: the store is a
    demo store (``tenant.membership.is_demo_store``) and the
    order is one a real receipt would be issued for. A specimen is a
    showcase of the document, never a tax document, so no other store
    offers it."""
    return is_demo_store() and receipt_issuable(order)


class SpecimenNotAvailable(Exception):
    """:func:`render_specimen_pdf` refused: the store is not a demo store,
    or the order is not one a receipt is issued for."""


class ReceiptNotIssuable(Exception):
    """:func:`generate_invoice` refused: the platform issues no receipt
    for this order now — it is not a shipped receipt order, or the store
    issues its receipts outside the platform (``MyDataConfig.is_ready``) —
    or a regeneration was asked for an order that has no receipt."""


class ReceiptDeferred(ReceiptNotIssuable):
    """:func:`generate_invoice` waits: the order has a refund or chargeback
    whose place on the receipt is not decided yet, because a refund claim
    still PENDING holds the room it needs (``order.accounting.credit_allocation``).
    Issuing the receipt now would document the sale without netting that
    money, and no credit would ever follow for it. Not final: the receipt
    is issued once the claim resolves (``order.tasks.allocate_credit_sources``
    asks for it again)."""


def _seller_snapshot() -> dict[str, str]:
    """The seller's identity as the store has it, blanks included.

    The settings are declared blank so a store never ships a
    plausible-but-wrong legal identity; the admin fills them in.
    """
    values = store_settings(INVOICE_SELLER_SETTING_KEYS.values())
    return {
        field: values[key] for field, key in INVOICE_SELLER_SETTING_KEYS.items()
    }


def _buyer_snapshot(order: Order) -> dict[str, str]:
    """Capture the buyer fields at issue time (order state is mutable
    until the document is frozen); the credit documents render the
    snapshot taken with the receipt they credit.

    A retail document needs no buyer address: Law 4308/2014 art. 12 par. 2
    names only the seller's, and the former par. 4 rule (the customer's
    name and address above EUR 50) was deleted by Law 5222/2025 art. 238
    par. 2. The address shown is the order's delivery address, which for
    a pickup-point order is the point's (#642).
    """
    return {
        "name": f"{order.first_name} {order.last_name}".strip(),
        "email": order.email,
        "phone": str(order.phone) if order.phone else "",
        "address_line_1": f"{order.street} {order.street_number}".strip(),
        "address_line_2": order.address_line_2,
        "city": order.city,
        "postal_code": order.zipcode,
        "country": (order.country.name if order.country_id else "")
        if hasattr(order, "country")
        else "",
        "region": (order.region.name if order.region_id else "")
        if hasattr(order, "region")
        else "",
    }


def _compute_vat_breakdown(order: Order) -> list[dict[str, Any]]:
    """Aggregate the order's taxable lines by VAT rate.

    Returns one dict per rate band sorted by rate descending (the Greek
    convention): ``{rate, subtotal, vat, gross}`` where values are
    decimals in the order's currency. The bands cover goods, shipping and
    the payment-method fee alike — the same lines the myDATA payload is
    built from (``order.accounting.taxation``), at the rates snapshotted on the
    order items, so a ``Vat`` row edited or deleted after checkout changes
    nothing here.

    Order-level discounts (promotions + loyalty) are allocated across
    the lines first — VAT is owed on what the customer actually paid.
    Gift-card amounts are payment, never allocated (order.checkout.discounts).
    """
    rows = breakdown_by_rate(order_vat_lines(order))
    allocation = _returned_before_receipt(order)
    if not allocation:
        return rows
    return _net_of(rows, allocation)


def _returned_before_receipt(
    order: Order, *, before: datetime | None = None
) -> dict[Decimal, Decimal]:
    """The gross per rate that moved back before the receipt, at the rates
    each refund was allocated when it was claimed or booked
    (``order.accounting.credit_allocation``): the one figure the receipt is netted by
    and ``refunded_before_receipt`` adds up."""

    rows = CreditAllocation.objects.counting().filter(
        order=order, moved_at__isnull=False
    )
    if before is not None:
        rows = rows.filter(moved_at__lt=before)
    out: dict[Decimal, Decimal] = {}
    for row in rows:
        out[row.rate] = out.get(row.rate, Decimal(0)) + Decimal(
            row.amount.amount
        )
    return out


def refunded_before_receipt(
    order: Order, *, before: datetime | None = None
) -> Decimal:
    """What was paid back for *order* before its receipt exists, and so
    reverses the sale: the allocations of the refunds (provider and cash,
    net of those a provider reported failed), the value returned onto gift
    cards and the chargebacks staff decided came with the goods back. It is
    what the receipt is netted by (``_compute_vat_breakdown``), so the two
    agree by construction: a duplicate payment given back is not in it, as
    it is not a return of the sale.

    The cut-off is the receipt row's creation: a NEW receipt nets
    everything returned so far (``before=None``); a row that exists is
    never recomputed, and where its cut-off is needed (the full-refund
    guard) *before* is its creation, so a refund made after it is left to
    its credit document and is never counted twice.

    A retail receipt documents the sale for the consideration actually
    paid, so money returned before it is issued reduces what it says, and
    no credit document follows for it (``order.accounting.credit_documents`` credits
    only what was refunded after the receipt row existed). A chargeback
    counts only once staff decided the goods came back
    (``ChargebackDecision``), by the moment of that decision; otherwise the
    card network took the money back, the merchant did not reverse the
    sale, and the receipt stands.
    """
    return sum(
        _returned_before_receipt(order, before=before).values(), Decimal(0)
    )


def _gross(rows: list[dict[str, Any]]) -> Decimal:
    return sum((Decimal(r["gross"]) for r in rows), Decimal(0))


def _net_of(
    rows: list[dict[str, Any]], allocation: dict[Decimal, Decimal]
) -> list[dict[str, Any]]:
    """*rows* less the stored *allocation* (gross per rate), the net of each
    rate derived cumulatively exactly as a credit document derives it
    (``credit_documents.credit_breakdown``) so the figures add up. Rates
    left with nothing drop out. An allocation the receipt cannot hold (more
    than a rate has) is taken up to what the rate holds."""

    held = {Decimal(r["rate"]): Decimal(r["gross"]) for r in rows}
    capped = {
        rate: min(gross, held.get(rate, Decimal(0)))
        for rate, gross in allocation.items()
        if held.get(rate, Decimal(0)) > 0
    }
    amount = sum(capped.values(), Decimal(0))
    if amount <= 0:
        return rows
    taken = {r["rate"]: r for r in credit_breakdown(rows, [], amount, capped)}
    out = []
    for row in rows:
        cut = taken.get(row["rate"])
        if cut is None:
            out.append(row)
            continue
        gross = Decimal(row["gross"]) - Decimal(cut["gross"])
        if gross <= 0:
            continue
        out.append(
            {
                "rate": row["rate"],
                "subtotal": str(
                    Decimal(row["subtotal"]) - Decimal(cut["subtotal"])
                ),
                "vat": str(Decimal(row["vat"]) - Decimal(cut["vat"])),
                "gross": str(gross),
            }
        )
    return out


def fully_refunded_before_receipt(
    order: Order, existing: Invoice | None = None
) -> bool:
    """True when what was paid back before the receipt covers the whole
    sale, so there is no consideration left to document and no receipt is
    issued. For a row that exists (a retry of one whose render failed) the
    cut-off is its creation."""
    refunded = refunded_before_receipt(
        order, before=existing.created_at if existing else None
    )
    return refunded > 0 and refunded >= _gross(
        breakdown_by_rate(order_vat_lines(order))
    )


def _not_issuable_reason(order: Order) -> str:
    return _(
        "A retail receipt is issued for a receipt order once it "
        "has shipped. Order #%(order_id)s is %(doc)s, status "
        "%(status)s."
    ) % {
        "order_id": order.id,
        "doc": order.get_document_type_display(),
        "status": order.get_status_display(),
    }


def _fully_refunded_reason(order: Order) -> str:
    return _(
        "Order #%(order_id)s was refunded in full before its "
        "receipt was issued, so there is no sale to document."
    ) % {"order_id": order.id}


def receipt_refusal(
    order: Order, existing: Invoice | None = None
) -> str | None:
    """Why the platform will not issue a receipt for *order* now, or
    ``None`` when it will."""
    if not receipt_issuable(order):
        return _not_issuable_reason(order)
    if (existing is None or not existing.mydata_mark) and (
        fully_refunded_before_receipt(order, existing)
    ):
        return _fully_refunded_reason(order)
    if not load_mydata_config().is_ready():
        return _(
            "This store issues its receipts outside the platform, "
            "so no receipt is created for order #%(order_id)s."
        ) % {"order_id": order.id}
    return None


def receipt_blockers(order: Order) -> str:
    """Decide any unallocated credit sources of *order* under its lock and
    describe what still keeps its receipt waiting, or ``""`` when nothing
    does."""
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        credit_allocation.allocate_order(locked)
        waiting = credit_allocation.undecided(locked)
    if waiting:
        return credit_blockers.describe_blockers(order)
    return ""


def _order_totals(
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


def _build_context(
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
        "seller": invoice.seller_snapshot,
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


def _render_pdf_bytes(context: dict[str, Any]) -> bytes:
    """Render ``invoices/invoice.html`` to PDF bytes via WeasyPrint.

    Imported lazily so importing this module doesn't hard-require the
    native GTK stack (WeasyPrint's dependency) — tests that mock the
    render step can therefore run on machines without cairo/pango.
    """

    html_string = render_to_string("invoices/invoice.html", context)
    return HTML(string=html_string).write_pdf()


@transaction.atomic
def _persist_invoice_row(
    order: Order, existing: Invoice | None, *, issuing: bool
) -> tuple[Invoice, list[dict[str, Any]], dict[str, Any]]:
    """Allocate the number and persist the Invoice row (no PDF).

    Deliberately SHORT and transactional: the counter allocation takes
    a row lock, so anything slow inside this block (notably the PDF
    render) would hold both the lock and an idle transaction open —
    see ``generate_invoice`` for why that matters.

    The order row is locked FIRST, the lock every refund path holds while
    it writes its ledger row (``PaymentLedger`` documents it). The receipt
    nets what the ledger holds when it is built and every later refund is
    credited by comparing its ``created_at`` with the row's, so the read
    and the row's creation must be one step: a refund inserted but not yet
    committed when the ledger is read is invisible to the netting, yet it
    predates the row, and no credit would ever cover it.

    *issuing* (a call that issues, not a re-render) re-judges
    :func:`receipt_issuable` on the locked row: the caller's order was
    read before the lock, and a cancel that committed since must find
    either no receipt (refused here) or one it sets aside
    (:func:`hold_receipt_for_cancel`, under the same lock).
    """
    locked = Order.objects.select_for_update().get(pk=order.pk)
    if issuing:
        _refuse_unless_issuable(locked)
    if existing is None:
        # The receipt nets what was returned before it, at the rates each
        # refund was allocated at: decide the sources nobody allocated yet
        # (a release that did not know about allocations booked them) so
        # none is left to be credited for money the receipt never held. A
        # source a PENDING claim keeps undecided cannot be netted, and once
        # the row exists it is never credited either: wait for the claim.
        credit_allocation.allocate_order(order)
        if credit_allocation.undecided(order):
            raise ReceiptDeferred(
                _(
                    "Order #%(order_id)s has a refund waiting for another "
                    "refund that is still being confirmed, so its receipt "
                    "is issued once that is settled."
                )
                % {"order_id": order.id}
            )
    # Re-judged under the lock: a refund that committed since the caller's
    # check may have returned the whole sale.
    _refuse_if_fully_refunded(order, existing)
    if existing is not None:
        # Preserve the original number + issue date so a regeneration
        # doesn't consume a fresh counter slot and leave the previous
        # one orphaned. The "corrective regen" use case is "the PDF is
        # wrong", not "this never happened" — and the same applies when
        # resuming a run whose render died after the row was committed.
        invoice = existing
        invoice_number = existing.invoice_number
        issue_date = existing.issue_date
    else:
        issue_date = timezone.localdate()
        invoice_number = InvoiceCounter.allocate(issue_date.year)
        invoice = Invoice(order=order)

    if existing is not None:
        # A row that exists keeps the figures it was issued with, MARK or
        # not. Once transmitted to AADE (has a MARK) they are LEGALLY
        # frozen (G0263: a corrective regen must not disagree with the
        # registered invoice); before that they are still the receipt's
        # cut-off: it netted what was returned before the row existed, and
        # money returned since is credited (``order.accounting.credit_documents``), so
        # recomputing on a retry or a forced regeneration would count it
        # twice.
        vat_breakdown = existing.vat_breakdown
        # EVERY key ``_order_totals`` produces, or the PDF silently loses
        # rows: the template renders shipping/payment_fee/discount behind
        # ``{% if %}`` and then prints ``totals.total`` unconditionally.
        # Carrying only three keys printed a total that still contained
        # the shipping and the fee while their rows were gone, so a
        # legally registered document went out to the customer with
        # arithmetic that does not add up.
        #
        # Decimals, like ``_order_totals``: the row's columns are
        # ``MoneyField``s, and ``floatformat`` renders a ``Money`` as an
        # empty string, so the registered PDF printed blank shipping,
        # subtotal and TOTAL amounts (and a zero ``Money`` is truthy, so
        # an empty payment-fee row appeared too).
        totals = {
            "subtotal": existing.subtotal.amount,
            "total_vat": existing.total_vat.amount,
            "shipping": existing.shipping.amount,
            "payment_fee": existing.payment_fee.amount,
            "discount": existing.discount.amount,
            "total": existing.total.amount,
        }
    else:
        vat_breakdown = _compute_vat_breakdown(order)
        totals = _order_totals(order, vat_breakdown)
    currency = order.amount_due.currency.code

    invoice.invoice_number = invoice_number
    invoice.issue_date = issue_date
    invoice.seller_snapshot = _seller_snapshot()
    invoice.buyer_snapshot = _buyer_snapshot(order)
    invoice.vat_breakdown = vat_breakdown
    invoice.subtotal = totals["subtotal"]
    invoice.total_vat = totals["total_vat"]
    invoice.shipping = totals["shipping"]
    invoice.payment_fee = totals["payment_fee"]
    invoice.discount = totals["discount"]
    invoice.total = totals["total"]
    invoice.currency = currency
    if existing is None:
        # Save so ``invoice.pk`` exists when the upload_to callable builds
        # the file path during the (post-commit) render step.
        invoice.save()
    else:
        # Only what rendering owns: *existing* was read before the order
        # lock, and the rest of the row (its registration, a cancel's hold
        # set since) belongs to the paths that write it.
        invoice.save(
            update_fields=[
                "seller_snapshot",
                "buyer_snapshot",
                "vat_breakdown",
                "subtotal",
                "subtotal_currency",
                "total_vat",
                "total_vat_currency",
                "shipping",
                "shipping_currency",
                "payment_fee",
                "payment_fee_currency",
                "discount",
                "discount_currency",
                "total",
                "total_currency",
                "currency",
                "updated_at",
            ]
        )
    return invoice, vat_breakdown, totals


def _refuse_unless_issuable(order: Order) -> None:
    """Refuse an order :func:`receipt_issuable` rejects."""
    if not receipt_issuable(order):
        raise ReceiptNotIssuable(_not_issuable_reason(order))


def _refuse_if_fully_refunded(order: Order, existing: Invoice | None) -> None:
    """Refuse a receipt that would document nothing: everything was
    returned before its row was created. Applies to any receipt not yet
    registered (a new one, or a row whose render is being retried); one with
    a MARK is frozen."""
    if (existing is None or not existing.mydata_mark) and (
        fully_refunded_before_receipt(order, existing)
    ):
        raise ReceiptNotIssuable(_fully_refunded_reason(order))


def generate_invoice(order: Order, *, force: bool = False) -> Invoice:
    """Idempotent invoice generation for a single order.

    Returns the existing Invoice if one exists WITH its PDF, unless
    ``force=True``. Never fabricates sequential numbers — always routes
    through :meth:`InvoiceCounter.allocate`. With ``force=True`` the
    original ``invoice_number`` and ``issue_date`` are preserved so the
    sequential register stays gap-free (Greek tax law forbids gaps) —
    only the PDF, snapshots, and derived totals are refreshed.

    The row write and the PDF render are deliberately split: every
    connection carries ``idle_in_transaction_session_timeout`` (10s,
    ``settings._db_options``) and a WeasyPrint render of a real invoice
    takes longer than that, so rendering inside the transaction had
    Postgres terminate the connection mid-render and NO invoice PDF was
    ever produced for any order. The row is committed first; the render
    then runs with no transaction open.

    A row committed by a run whose render then failed is resumed rather
    than returned as-is — otherwise the early return would hand back a
    PDF-less invoice forever.

    Issuing is where the platform's rule lives, because this is the one
    step that allocates a number: a call without ``force`` issues, so it
    is refused for an order :func:`receipt_issuable` rejects and while
    the store issues its receipts outside the platform, even when a row
    already exists (an old one would otherwise go on to AADE).
    ``force=True`` only re-renders an existing receipt and never creates
    one. Every refusal raises :class:`ReceiptNotIssuable`, whoever asked.
    """
    existing = Invoice.objects.filter(order_id=order.id).first()
    if force:
        # Re-rendering is for the receipt of a receipt order, whatever
        # status the order has moved on to; a row an invoice order kept
        # from before the rule is not a receipt to print again.
        if (
            existing is None
            or order.document_type != OrderDocumentTypeEnum.RECEIPT.value
        ):
            raise ReceiptNotIssuable(
                _("Order #%(order_id)s has no receipt to regenerate.")
                % {"order_id": order.id}
            )
        _refuse_if_fully_refunded(order, existing)
    else:
        if (why := receipt_refusal(order, existing)) is not None:
            raise ReceiptNotIssuable(why)
        if existing is not None and existing.has_document():
            logger.debug(
                "Invoice %s already exists for order %s — returning existing",
                existing.invoice_number,
                order.id,
            )
            return existing

    invoice, vat_breakdown, totals = _persist_invoice_row(
        order, existing, issuing=not force
    )

    # Render under the buyer's preferred language so e.g. a German
    # shopper gets a German-labelled invoice even though the seller
    # operates primarily in Greek. OUTSIDE the transaction — see above.
    language = get_order_language(order)
    with translation_override(language):
        pdf_bytes = _render_pdf_bytes(
            _build_context(order, invoice, vat_breakdown, totals)
        )

    stored = _store_pdf(invoice, pdf_bytes)
    if stored is None:
        logger.info(
            "Receipt %s of order %s changed while it rendered (registered, "
            "or regenerated again); the newer one renders it",
            invoice.invoice_number,
            order.id,
        )
        return Invoice.objects.get(pk=invoice.pk)
    logger.info(
        "Generated invoice %s for order %s (%s bytes)",
        invoice.invoice_number,
        order.id,
        len(pdf_bytes),
    )
    return stored


def _rendered_from(invoice: Invoice) -> tuple[Any, ...]:
    """What of the row a receipt PDF prints and a later write can change:
    AADE's MARK, the seller and buyer snapshots a regeneration takes again,
    and the movement block (the figures are frozen once the row exists)."""
    return (
        invoice.mydata_mark,
        invoice.seller_snapshot,
        invoice.buyer_snapshot,
        invoice.movement,
    )


def _store_pdf(invoice: Invoice, pdf_bytes: bytes) -> Invoice | None:
    """Store the PDF just rendered for *invoice* in place of the one the
    row holds, and return the row; ``None``, storing nothing, when the row
    no longer holds what the PDF was rendered from (:func:`_rendered_from`):
    AADE's registration landed while it rendered (which clears the PDF it
    found and renders its own, ``mydata.service._persist_success``), or a
    later regeneration saved newer snapshots and renders those.

    The old file is removed only now that its replacement is rendered, so
    a render that fails leaves the row and its file as they were. It is
    removed first so the new one lands at the same storage key (Django's
    ``get_available_name`` would add a suffix and orphan the old one), and
    the row stops naming it in a commit of its own before it goes: a write
    of the new file that fails leaves a row with no PDF, which
    ``send_invoice_to_mydata`` and the receipt email see and render again,
    never a row naming a file that is gone."""
    rendered = _rendered_from(invoice)
    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if _rendered_from(locked) != rendered:
            return None
        stale = locked.document_file.name
        if stale:
            locked.document_file = ""
            locked.save(update_fields=["document_file"])
    if stale:
        locked.document_file.storage.delete(stale)
    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if _rendered_from(locked) != rendered:
            return None
        if locked.document_file:
            # Another render of the same row stored its PDF meanwhile.
            return locked
        locked.document_file.save(
            f"{locked.invoice_number}.pdf", ContentFile(pdf_bytes), save=False
        )
        locked.save(update_fields=["document_file"])
    return locked


def render_specimen_pdf(order: Order) -> bytes:
    """Render the specimen («ΔΕΙΓΜΑ») of the order's retail receipt.

    The same template and context as the real receipt, built from an
    unsaved :class:`Invoice` and the live order, with a watermark and no
    QR. Nothing is persisted: no row, no :class:`InvoiceCounter` slot, no
    file, no myDATA call, so a specimen can neither be issued nor
    submitted. Refuses (:class:`SpecimenNotAvailable`) outside a demo
    store, whoever asks.
    """
    if not specimen_available(order):
        raise SpecimenNotAvailable(
            _("Order #%(order_id)s has no specimen receipt.")
            % {"order_id": order.id}
        )
    vat_breakdown = _compute_vat_breakdown(order)
    totals = _order_totals(order, vat_breakdown)
    with translation_override(get_order_language(order)):
        specimen = Invoice(
            order=order,
            invoice_number=_("SPECIMEN"),
            issue_date=timezone.localdate(),
            seller_snapshot=_seller_snapshot(),
            buyer_snapshot=_buyer_snapshot(order),
            currency=order.amount_due.currency.code,
        )
        return _render_pdf_bytes(
            _build_context(
                order, specimen, vat_breakdown, totals, specimen=True
            )
        )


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
    context = {
        "invoice": credit,
        "document_number": credit.credit_number,
        "is_credit": True,
        "credited_invoice": invoice,
        "order": order,
        "items": [],
        "seller": invoice.seller_snapshot,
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
    with translation_override(language):
        pdf_bytes = _render_pdf_bytes(context)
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
