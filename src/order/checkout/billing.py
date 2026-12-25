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
from typing import Any, cast

from django.core.exceptions import ValidationError
from django.db.models import Field
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ErrorDetail
from rest_framework.exceptions import ValidationError as DRFValidationError
lazy from django_stubs_ext import StrOrPromise

from b2b.validators import normalise_greek_vat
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
    office and the activity. A step of :func:`invoice_details`."""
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


class BillingCountryInvalid(Exception):
    """A billing country that is not a two-letter ISO code."""


def normalise_billing_country(value: str) -> str:
    """The billing country as stored: uppercase ISO alpha-2, or blank.

    The one rule for the checkout field and for :func:`invoice_details`;
    raises :class:`BillingCountryInvalid` for anything else.
    """
    cleaned = (value or "").strip().upper()
    if cleaned and (len(cleaned) != 2 or not cleaned.isalpha()):
        raise BillingCountryInvalid(value)
    return cleaned


#: What a billing country that is not a two-letter ISO code answers.
BILLING_COUNTRY_INVALID = _("Country must be a 2-letter ISO code (e.g. GR).")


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

    return invoice_details(attrs, pickup=pickup)


def invoice_details(
    attrs: Mapping[str, Any], *, pickup: bool
) -> dict[str, str]:
    """Judge the buyer's identity and billing address of an invoice and
    return the nine :attr:`Order.BILLING_FIELDS` values to store.

    The one rule for a checkout (:func:`billing_fields`, after its feature
    gate) and for an edit of a placed order (``order.edit_rules``): the ΑΦΜ
    is named and a valid Greek one, the company, tax office and activity
    are named, and the billing address is either named in full or, for an
    order delivered to the buyer, copied from the delivery address.
    """
    missing = missing_invoice_identity(attrs)
    # The ΑΦΜ first, alone: without a valid one the rest is not asked for.
    if "billing_vat_id" in missing:
        raise InvoiceDetailsRefused(
            {"billing_vat_id": missing["billing_vat_id"]},
            code="vat_id_required",
        )
    try:
        billing_vat_id = normalise_greek_vat(attrs["billing_vat_id"])
    except DRFValidationError as exc:
        # ``normalise_greek_vat`` raises one error, with its code.
        refusal = cast(list[ErrorDetail], exc.detail)[0]
        raise InvoiceDetailsRefused(
            {"billing_vat_id": str(refusal)}, code=str(refusal.code)
        ) from exc
    if missing:
        raise InvoiceDetailsRefused(missing, code="required")
    try:
        billing_country = normalise_billing_country(
            attrs.get("billing_country") or ""
        )
    except BillingCountryInvalid as exc:
        raise InvoiceDetailsRefused(
            {"billing_country": BILLING_COUNTRY_INVALID},
            code="country_code_invalid",
        ) from exc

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

    values = {
        "billing_vat_id": billing_vat_id,
        "billing_country": billing_country,
        "billing_company_name": attrs.get("billing_company_name") or "",
        "billing_tax_office": attrs.get("billing_tax_office") or "",
        "billing_activity": attrs.get("billing_activity") or "",
        "billing_street": billing_street,
        "billing_street_number": billing_street_number,
        "billing_city": billing_city,
        "billing_zipcode": billing_zipcode,
    }
    # A billing address copied from the delivery address can be longer than
    # the billing field it lands in (the delivery fields are wider): refuse
    # it as a field error, never as a database one.
    too_long = {
        field: " ".join(exc.messages)
        for field, value in values.items()
        if (exc := _field_refuses(field, value)) is not None
    }
    if too_long:
        raise InvoiceDetailsRefused(too_long, code="max_length")
    return values


def _field_refuses(field: str, value: str) -> ValidationError | None:
    """What the ``Order`` field *field* refuses of *value*, as its own
    validators say it, or ``None``."""
    model_field = Order._meta.get_field(field)
    assert isinstance(model_field, Field)
    try:
        model_field.run_validators(value)
    except ValidationError as exc:
        return exc
    return None
