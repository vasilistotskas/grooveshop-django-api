"""Retail receipt generation service.

Given an :class:`Order`, this module issues its retail receipt (the
platform's myDATA 11.1 document, issued when the order ships): it
allocates an atomic sequential number via :class:`InvoiceCounter`,
renders the PDF and stores it in private media. Whether a receipt may be
issued is ``order.accounting.receipt_rules``; the template context and the
render, a retail credit document's (11.4) included, are
``order.accounting.receipt_render``. The customer-facing download goes
through ``OrderViewSet.invoice_download`` which streams the bytes via
Django auth — no raw storage URLs are ever exposed to clients.

The platform issues no invoice (Τιμολόγιο): from 2.11.2026 AADE decision
Α.1128/2025 requires invoices to come from a licensed provider or AADE's
timologio app, so ``document_type=INVOICE`` orders never reach this
module (see ``order.accounting.mydata.types``).

The heavy lifting is split into small helpers so the unit tests can
pin ``_compute_vat_breakdown`` and ``receipt_render.build_context`` without
spinning up WeasyPrint's native stack:

- :func:`generate_invoice` — idempotent entry point; returns the
  existing Invoice if one already exists for the order, and refuses
  (:class:`ReceiptNotIssuable`) an order the platform issues no receipt
  for.
- :func:`_compute_vat_breakdown` — aggregates the order's taxable lines
  (goods, shipping, payment fee; ``order.accounting.taxation``) by VAT rate so the
  invoice shows one row per rate band (24 %, 13 %, 6 %, 0 %).

Seller metadata (company name, VAT ID / AFM, registration number,
address) is read from :class:`extra_settings.models.Setting` so ops
can change it without a migration. Missing settings fall back to
reasonable placeholders that make it obvious in dev — the field names
are documented in ``INVOICE_SELLER_SETTING_KEYS`` below.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import override as translation_override

from core.store_settings import store_settings
from core.utils.i18n import get_order_language, store_language
from order.accounting import receipt_render
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_documents import credit_breakdown
from order.accounting.receipt_rules import (
    ReceiptDeferred,
    ReceiptNotIssuable,
    clear_receipt_flags,
    receipt_issuable,
    receipt_refusal,
    refuse_if_fully_refunded,
    refuse_unless_issuable,
    returned_before_receipt,
)
from order.accounting.taxation import breakdown_by_rate, order_vat_lines
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.receipt import ReceiptFlag
from order.models.history import OrderHistory
from order.models.invoice import Invoice, InvoiceCounter
from order.models.order import Order
from tenant.membership import is_demo_store

logger = logging.getLogger(__name__)


# The seller's identity is not an invoicing concept — the same facts are
# published on the storefront under e-Commerce Directive art. 5 and
# N. 4919/2022 art. 22. One definition lives in ``tenant.legal_identity``
# so an invoice can never name a different seller than the site does.
from tenant.legal_identity import SELLER_SETTING_KEYS  # noqa: E402

INVOICE_SELLER_SETTING_KEYS = SELLER_SETTING_KEYS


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
    allocation = returned_before_receipt(order)
    if not allocation:
        return rows
    return _net_of(rows, allocation)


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


class SpecimenNotAvailable(Exception):
    """:func:`render_specimen_pdf` refused: the store is not a demo store,
    or the order is not one a receipt is issued for."""


def specimen_available(order: Order) -> bool:
    """True when the order may show a specimen receipt: the store is a
    demo store (``tenant.membership.is_demo_store``) and the
    order is one a real receipt would be issued for. A specimen is a
    showcase of the document, never a tax document, so no other store
    offers it."""
    return is_demo_store() and receipt_issuable(order)


@transaction.atomic
def _persist_invoice_row(
    order: Order, existing: Invoice | None, *, issuing: bool
) -> tuple[Invoice, list[dict[str, Any]], dict[str, Any]] | None:
    """Allocate the number and persist the Invoice row (no PDF). ``None``,
    with nothing written, when another call issued the receipt since the
    caller looked and found none (*existing*).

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

    *issuing* (a call that issues, not a re-render) re-judges the order
    on the locked row (:func:`refuse_unless_issuable`): the caller's was
    read before the lock. A cancel that committed since must find either
    no receipt (refused here) or one it sets aside
    (:func:`hold_receipt_for_cancel`, under the same lock), and an order
    that closed unpaid since gets no first receipt.
    """
    locked = Order.objects.select_for_update().get(pk=order.pk)
    if issuing:
        refuse_unless_issuable(locked, existing)
    if existing is None:
        if Invoice.objects.in_force().filter(order=locked).exists():
            return None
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
    refuse_if_fully_refunded(order, existing)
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
        # EVERY key ``receipt_render.order_totals`` produces, or the PDF silently loses
        # rows: the template renders shipping/payment_fee/discount behind
        # ``{% if %}`` and then prints ``totals.total`` unconditionally.
        # Carrying only three keys printed a total that still contained
        # the shipping and the fee while their rows were gone, so a
        # legally registered document went out to the customer with
        # arithmetic that does not add up.
        #
        # Decimals, like ``receipt_render.order_totals``: the row's columns are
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
        totals = receipt_render.order_totals(order, vat_breakdown)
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
        clear_receipt_flags(locked, *ReceiptFlag)
        _note_what_it_leaves(locked, invoice)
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


def _note_what_it_leaves(order: Order, invoice: Invoice) -> None:
    """*invoice* was just issued in place of one canceled in myDATA: what it
    does not say of the sale, for the order's history. Judged now and not when
    staff asked for it: one that waited for a refund is issued later
    (``ReceiptDeferred``), and its parcel may have left meanwhile. *order* is
    the locked row. A sale that was put back has a note of its own
    (``order.lifecycle.kept_goods``)."""
    replaced = (
        Invoice.objects.filter(order=order, superseded_at__isnull=False)
        .order_by("-superseded_at")
        .first()
    )
    if (
        replaced is None
        or replaced.superseded_at == order.sale_restored_at
        or order.shipped_at is None
    ):
        return
    left = timezone.localtime(order.shipped_at)
    said = []
    with translation_override(store_language()):
        if replaced.movement:
            said.append(
                _(
                    "The movement of the goods stays without a document: "
                    "none can be issued after it."
                )
            )
        if (left.year, left.month) < (
            invoice.issue_date.year,
            invoice.issue_date.month,
        ):
            said.append(
                _(
                    "The VAT of the sale is due for the period the parcel left "
                    "(%(date)s). If the new receipt is in a later VAT period, "
                    "leave its VAT out of the return of that period, and keep "
                    "it in the return of the period the parcel left."
                )
                % {"date": date_format(left)}
            )
        if said:
            number = _("Receipt %(number)s:") % {
                "number": invoice.invoice_number
            }
            OrderHistory.log_note(order=order, note=" ".join([number, *said]))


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
    is refused for an order :func:`receipt_issuable` rejects, for one that
    closed unpaid before the receipt existed, and while
    the store issues its receipts outside the platform, even when a row
    already exists (an old one would otherwise go on to AADE).
    ``force=True`` only re-renders an existing receipt and never creates
    one. Every refusal raises :class:`ReceiptNotIssuable`, whoever asked.
    """
    existing = Invoice.objects.of(order)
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
        refuse_if_fully_refunded(order, existing)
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

    persisted = _persist_invoice_row(order, existing, issuing=not force)
    if persisted is None:
        # The call that issued it renders it, and sends it.
        return Invoice.objects.in_force().get(order=order)
    invoice, vat_breakdown, totals = persisted

    # Render under the buyer's preferred language so e.g. a German
    # shopper gets a German-labelled invoice even though the seller
    # operates primarily in Greek. OUTSIDE the transaction — see above.
    language = get_order_language(order)
    with translation_override(language):
        pdf_bytes = receipt_render.render_pdf_bytes(
            receipt_render.build_context(order, invoice, vat_breakdown, totals)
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
    found and renders its own, ``mydata.persistence.persist_success``), or a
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
    totals = receipt_render.order_totals(order, vat_breakdown)
    with translation_override(get_order_language(order)):
        specimen = Invoice(
            order=order,
            invoice_number=_("SPECIMEN"),
            issue_date=timezone.localdate(),
            seller_snapshot=_seller_snapshot(),
            buyer_snapshot=_buyer_snapshot(order),
            currency=order.amount_due.currency.code,
        )
        return receipt_render.render_pdf_bytes(
            receipt_render.build_context(
                order, specimen, vat_breakdown, totals, specimen=True
            )
        )
