"""What a product page says about the product's safety.

Regulation (EU) 2023/988, art. 19: an offer made at a distance shows who
makes the product (a), who answers for it in the Union when the maker is
outside it (b) and its warnings (d). ``ProductRetrieveSerializer`` serves
them; what identifies the product (c) is already in the product's own
fields (its pictures, ``mpn``, ``gtin``).
"""

from __future__ import annotations

from dataclasses import astuple, dataclass

from product.models.manufacturer import Manufacturer
from tenant import legal_identity


@dataclass(frozen=True, slots=True)
class SafetyContact:
    """A name with the addresses it can be reached at; ``None`` for what
    is not known. Only the store's own can be partly known: a
    manufacturer's row is complete by its constraints."""

    name: str | None
    postal_address: str | None
    email: str | None
    website: str | None


def _contact(
    name: str, postal_address: str, email: str, website: str
) -> SafetyContact | None:
    contact = SafetyContact(
        name or None, postal_address or None, email or None, website or None
    )
    return contact if any(astuple(contact)) else None


def store_contact() -> SafetyContact | None:
    """The current store as a manufacturer: its legal identity, the one its
    legal pages and invoices print."""
    identity = legal_identity.merchant_legal_identity()
    return _contact(
        str(identity["name"]),
        legal_identity.postal_address(identity),
        str(identity["email"]),
        "",
    )


def manufacturer_contact(
    manufacturer: Manufacturer | None,
) -> SafetyContact | None:
    if manufacturer is None:
        return None
    if manufacturer.is_store:
        return store_contact()
    return _contact(
        manufacturer.name,
        manufacturer.postal_address,
        manufacturer.email,
        manufacturer.website,
    )


def responsible_contact(
    manufacturer: Manufacturer | None,
) -> SafetyContact | None:
    """The responsible person in the Union, ``None`` where the law asks for
    none."""
    if manufacturer is None:
        return None
    return _contact(
        manufacturer.responsible_name,
        manufacturer.responsible_postal_address,
        manufacturer.responsible_email,
        manufacturer.responsible_website,
    )
