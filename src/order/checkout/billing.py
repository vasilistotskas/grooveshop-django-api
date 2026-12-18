"""B2B invoice details judged at checkout.

Cross-field rules for ``document_type=INVOICE`` versus ``RECEIPT``: the
``b2b_invoicing`` store feature gate, the required counterparty identity
(ΑΦΜ, company name, tax office, activity), and the billing address
(explicitly copied from delivery for home delivery, or named explicitly
for a pickup-point order). A retail receipt blanks all nine
:attr:`order.models.order.Order.BILLING_FIELDS`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.utils.translation import gettext_lazy as _
lazy from django_stubs_ext import StrOrPromise

from order.models.order import Order
from tenant import features


class InvoiceDetailsRefused(Exception):
    """Checkout B2B billing fields refused by the invoice rules."""

    def __init__(self, errors: dict[str, Any], *, code: str) -> None:
        self.errors = errors
        self.code = code
        super().__init__(code)


def missing_invoice_identity(
    values: Mapping[str, Any],
) -> dict[str, StrOrPromise]:
    """What an invoice must name and ``values`` leaves blank: the ΑΦΜ and,
    as a Greek invoice must name the counterparty, the company, the tax
    office and the activity. One rule for a checkout and for an edit of a
    placed order (``order.edit_rules``)."""
    missing: dict[str, StrOrPromise] = {}
    if not values.get("billing_vat_id"):
        missing["billing_vat_id"] = _(
            "A valid ΑΦΜ is required when requesting an "
            "invoice (document_type=INVOICE)."
        )
    for field, label in (
        ("billing_company_name", _("Company name is required.")),
        ("billing_tax_office", _("Tax office (ΔΟΥ) is required.")),
        ("billing_activity", _("Business activity is required.")),
    ):
        if not (values.get(field) or "").strip():
            missing[field] = label
    return missing


def billing_fields(attrs: Mapping[str, Any], *, pickup: bool) -> dict[str, str]:
    """Judge the B2B invoice details of a checkout payload and return the
    nine :attr:`Order.BILLING_FIELDS` values to store."""
    document_type = attrs.get("document_type", "RECEIPT")
    if document_type != "INVOICE":
        # A retail receipt carries NO buyer tax identity — blank anything a
        # stale or hand-crafted client smuggled in, or the invoice PDF
        # template (which branches on billing_company_name) renders a B2B
        # block on a receipt.
        return {field: "" for field in Order.BILLING_FIELDS}

    if not features.feature_on("b2b_invoicing"):
        raise InvoiceDetailsRefused(
            {"document_type": _("B2B invoicing is currently disabled.")},
            code="invoicing_disabled",
        )

    missing = missing_invoice_identity(attrs)
    # The ΑΦΜ first, alone: without it the rest is not asked for.
    if "billing_vat_id" in missing:
        raise InvoiceDetailsRefused(
            {"billing_vat_id": missing["billing_vat_id"]},
            code="vat_id_required",
        )
    if missing:
        raise InvoiceDetailsRefused(missing, code="required")
    billing_vat_id = attrs["billing_vat_id"]

    # Blank billing address ⇒ the buyer said "same as delivery". Copy
    # EXPLICITLY so the Order row snapshots the invoice address instead of
    # relying on read-time fallbacks. A PARTIAL explicit address is
    # rejected — the invoice would otherwise mix the billing street with
    # the shipping city.
    if not (attrs.get("billing_street") or "").strip():
        if pickup:
            # The delivery address is the pickup point's, never the
            # company's: an invoice to a locker names it explicitly.
            raise InvoiceDetailsRefused(
                {
                    "billing_street": _(
                        "Enter the company's address: a pickup point "
                        "is not one."
                    )
                },
                code="required",
            )
        billing_street = attrs.get("street") or ""
        billing_street_number = attrs.get("street_number") or ""
        billing_city = attrs.get("city") or ""
        billing_zipcode = attrs.get("zipcode") or ""
    else:
        address_errors: dict[str, Any] = {}
        for field, label in (
            ("billing_city", _("Billing city is required.")),
            ("billing_zipcode", _("Billing zipcode is required.")),
        ):
            if not (attrs.get(field) or "").strip():
                address_errors[field] = label
        if address_errors:
            raise InvoiceDetailsRefused(address_errors, code="required")
        billing_street = attrs.get("billing_street") or ""
        billing_street_number = attrs.get("billing_street_number") or ""
        billing_city = attrs.get("billing_city") or ""
        billing_zipcode = attrs.get("billing_zipcode") or ""

    return {
        "billing_vat_id": billing_vat_id,
        "billing_country": attrs.get("billing_country") or "",
        "billing_company_name": attrs.get("billing_company_name") or "",
        "billing_tax_office": attrs.get("billing_tax_office") or "",
        "billing_activity": attrs.get("billing_activity") or "",
        "billing_street": billing_street,
        "billing_street_number": billing_street_number,
        "billing_city": billing_city,
        "billing_zipcode": billing_zipcode,
    }
