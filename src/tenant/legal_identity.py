"""The merchant's legal identity — who is actually selling.

This is one set of facts serving two obligations that are easy to treat
as unrelated:

1. **Invoices.** Greek tax law requires the seller's ΑΦΜ, ΔΟΥ, ΓΕΜΗ and
   registered address on every issued invoice (``order.accounting.invoicing``).
2. **The storefront.** The identity must ALSO be published on the site
   itself, which is a separate obligation with a separate legal basis:

   - e-Commerce Directive 2000/31/EC art. 5(1) — the name (a), the
     geographic address of establishment (b), contact details allowing
     rapid and direct communication (c), the trade register and
     registration number (d), and the VAT identification number (g),
     all "easily, directly and permanently accessible".
   - N. 4919/2022 art. 22 §3 — the ΓΕΜΗ number on the e-shop.
   - N. 4919/2022 art. 22 §4 — the legal form, company name, registered
     seat and, where it applies, that the company is in liquidation,
     "σε εμφανές σημείο" (in a prominent place). Fine for omission is
     €200-500 under art. 50(γ).

The data already existed for (1) as ``INVOICE_SELLER_*`` settings and
was simply never published for (2). Keeping ONE map here — rather than
adding a parallel set of merchant-identity fields on ``Tenant`` — means
the merchant fills this in once and the invoice and the storefront can
never disagree about who the seller is. Two sources would drift, and a
disagreement between an invoice and the published identity is exactly
the kind of discrepancy that draws a complaint.

The ``INVOICE_SELLER_`` key prefix is now narrower than the use, but the
keys hold live per-tenant data and renaming them buys nothing a comment
does not.

Values live in ``extra_settings``, which is TENANT-schema scoped, so
every read here resolves for the tenant the request is running in.
Callers must therefore already be in tenant context — the public schema
has no store to describe.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from django.utils.translation import get_language, pgettext_lazy
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.store_settings import store_settings
from country.models import Country

#: Field name on the returned identity -> ``extra_settings`` key.
#: ``order.accounting.invoicing`` imports this: invoicing is a CONSUMER of the
#: merchant's identity, so the definition belongs here and the
#: dependency points this way, not the reverse.
SELLER_SETTING_KEYS: Mapping[str, str] = {
    "name": "INVOICE_SELLER_NAME",
    "distinctive_title": "INVOICE_SELLER_DISTINCTIVE_TITLE",
    "legal_form": "INVOICE_SELLER_LEGAL_FORM",
    "vat_id": "INVOICE_SELLER_VAT_ID",
    "tax_office": "INVOICE_SELLER_TAX_OFFICE",
    "registration_number": "INVOICE_SELLER_REGISTRATION_NUMBER",
    "business_activity": "INVOICE_SELLER_BUSINESS_ACTIVITY",
    "address_line_1": "INVOICE_SELLER_ADDRESS_LINE_1",
    "address_line_2": "INVOICE_SELLER_ADDRESS_LINE_2",
    "city": "INVOICE_SELLER_CITY",
    "postal_code": "INVOICE_SELLER_POSTAL_CODE",
    "country": "INVOICE_SELLER_COUNTRY",
    "phone": "INVOICE_SELLER_PHONE",
    "email": "INVOICE_SELLER_EMAIL",
}

#: Booleans are read separately — ``Setting.get`` returns them typed,
#: and folding them into the string map above would stringify them.
IN_LIQUIDATION_KEY = "INVOICE_SELLER_IN_LIQUIDATION"

#: What art. 22 §4 and ECD art. 5 actually require to be published.
#: ``tax_office`` and ``business_activity`` are invoice concerns, not
#: disclosure ones, so they are deliberately absent — publishing more
#: than is required is the merchant's call, not a default. So is
#: ``distinctive_title``: it never replaces the legal ``name``, which stays
#: required, and a blank one is not a gap.
REQUIRED_DISCLOSURE_FIELDS: tuple[str, ...] = (
    "name",
    "legal_form",
    "registration_number",
    "vat_id",
    "address_line_1",
    "city",
    "postal_code",
    "country",
    "email",
)


#: What a tax document needs about the seller. Greek law puts the ΑΦΜ and
#: ΔΟΥ on every document the seller issues, and myDATA refuses to take a
#: submission without the ΑΦΜ (``order.accounting.mydata.service``). Unlike
#: ``REQUIRED_DISCLOSURE_FIELDS`` this only matters to a store that
#: actually issues tax documents (``MYDATA_ENABLED``).
REQUIRED_TAX_DOCUMENT_FIELDS: tuple[str, ...] = (
    "name",
    "vat_id",
    "tax_office",
)

#: What a product page needs when the store is the manufacturer: a name, a
#: whole postal address and an electronic one (Regulation (EU) 2023/988
#: art. 19(a), ``product.safety``).
REQUIRED_MANUFACTURER_FIELDS: tuple[str, ...] = (
    "name",
    "address_line_1",
    "city",
    "postal_code",
    "country",
    "email",
)
#: The parts without which an address is not one.
_REQUIRED_ADDRESS_FIELDS: tuple[str, ...] = (
    "address_line_1",
    "city",
    "postal_code",
    "country",
)

#: Owner-facing name of each required field, for the admin pages that say
#: what is missing.
IDENTITY_FIELD_LABELS: Mapping[str, StrOrPromise] = {
    "name": pgettext_lazy("legal details alert", "Company name"),
    "legal_form": pgettext_lazy(
        "legal details alert", "Legal form (e.g. sole trader, IKE, AE)"
    ),
    "registration_number": pgettext_lazy("legal details alert", "GEMI number"),
    "vat_id": pgettext_lazy("legal details alert", "VAT ID (ΑΦΜ)"),
    "tax_office": pgettext_lazy("legal details alert", "Tax office (ΔΟΥ)"),
    "address_line_1": pgettext_lazy(
        "legal details alert", "Address (street and number)"
    ),
    "city": pgettext_lazy("legal details alert", "City"),
    "postal_code": pgettext_lazy("legal details alert", "Postal code"),
    "country": pgettext_lazy("legal details alert", "Country"),
    "email": pgettext_lazy("legal details alert", "Contact email"),
}


def merchant_legal_identity() -> dict[str, object]:
    """The current tenant's published legal identity.

    Every value is returned as stored, including blanks. Blanks are
    meaningful: a merchant who has not filled these in is not compliant,
    and the caller needs to be able to SEE that rather than receive a
    plausible-looking fallback.
    """
    values = store_settings((*SELLER_SETTING_KEYS.values(), IN_LIQUIDATION_KEY))
    identity: dict[str, object] = {
        field: str(values[key]).strip()
        for field, key in SELLER_SETTING_KEYS.items()
    }
    identity["in_liquidation"] = bool(values[IN_LIQUIDATION_KEY])
    return identity


def _blank(
    fields: tuple[str, ...], identity: Mapping[str, object] | None
) -> list[str]:
    identity = merchant_legal_identity() if identity is None else identity
    return [f for f in fields if not str(identity.get(f, "")).strip()]


def missing_disclosure_fields(
    identity: Mapping[str, object] | None = None,
) -> list[str]:
    """Which legally required fields the merchant has left blank.

    Lets the admin and the onboarding flow surface the gap before it
    becomes a fine, instead of discovering it from a complaint. A caller
    that checks several field sets passes the ``identity`` it already
    read, so the settings are fetched once.
    """
    return _blank(REQUIRED_DISCLOSURE_FIELDS, identity)


def missing_tax_document_fields(
    identity: Mapping[str, object] | None = None,
) -> list[str]:
    """Which fields a tax document needs that are still blank."""
    return _blank(REQUIRED_TAX_DOCUMENT_FIELDS, identity)


def missing_manufacturer_fields(
    identity: Mapping[str, object] | None = None,
) -> list[str]:
    """Which fields a store that is a product's manufacturer has left
    blank."""
    return _blank(REQUIRED_MANUFACTURER_FIELDS, identity)


def _text(identity: Mapping[str, object], field: str) -> str:
    return str(identity.get(field, "")).strip()


def _country_name(value: str) -> str:
    """The name, in the active language, of the country *value* is the code
    of. The setting is free text: anything else is printed as written."""
    if len(value) != 2:
        return value
    country = (
        Country.objects.filter(alpha_2=value.upper())
        .prefetch_related("translations")
        .first()
    )
    if country is None:
        return value
    return (
        country.safe_translation_getter(
            "name", language_code=get_language(), any_language=True
        )
        or value
    )


def _address_lines(identity: Mapping[str, object]) -> list[str]:
    """The filled-in lines of the address, as a letter writes them."""
    place = " ".join(
        v
        for v in (_text(identity, "postal_code"), _text(identity, "city"))
        if v
    )
    lines = (
        _text(identity, "address_line_1"),
        _text(identity, "address_line_2"),
        ", ".join(
            v for v in (place, _country_name(_text(identity, "country"))) if v
        ),
    )
    return [line for line in lines if line]


def postal_address(identity: Mapping[str, object]) -> str:
    """The store's whole postal address, one line per line; empty while a
    part it needs is blank, never half an address."""
    if _blank(_REQUIRED_ADDRESS_FIELDS, identity):
        return ""
    return "\n".join(_address_lines(identity))


@dataclass(frozen=True, slots=True)
class IdentityLine:
    """One line of the identity as a customer document prints it: a value,
    with the label that says what it is (none for the name and address)."""

    value: str
    label: StrOrPromise = ""


def identity_lines(identity: Mapping[str, object]) -> list[IdentityLine]:
    """The filled-in fields of *identity* as printed lines, in the order a
    reader looks for them: who (name, legal form, distinctive title), where
    (address), the registrations (ΑΦΜ, ΓΕΜΗ) and how to reach them.

    A blank field prints nothing, never a placeholder: the order
    confirmation and the legal pages show what the merchant has filled in,
    and the admin's legal-identity alert is where a gap is reported.
    """

    def text(field: str) -> str:
        return _text(identity, field)

    who = ", ".join(v for v in (text("name"), text("legal_form")) if v)
    if who and identity.get("in_liquidation"):
        who = f"{who} ({_('in liquidation')})"
    lines = [
        IdentityLine(who),
        IdentityLine(text("distinctive_title"), _("Distinctive title")),
        *(IdentityLine(line) for line in _address_lines(identity)),
        IdentityLine(text("vat_id"), _("VAT number (ΑΦΜ)")),
        IdentityLine(text("registration_number"), _("GEMI number")),
        IdentityLine(text("phone"), _("Phone")),
        IdentityLine(text("email"), _("Email")),
    ]
    return [line for line in lines if line.value]
