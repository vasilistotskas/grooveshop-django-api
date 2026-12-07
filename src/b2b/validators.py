"""Greek ΑΦΜ (tax identification number) normalisation and validation.

:func:`normalise_greek_vat` is the single boundary entry point shared by
``OrderCreateFromCartSerializer`` and ``BusinessProfileWriteSerializer``:
it strips optional ``EL``/``GR`` prefixes and surrounding whitespace,
enforces the 9-digit format, and runs the checksum.
"""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError as DRFValidationError


def is_valid_greek_vat(value: str) -> bool:
    """Checksum for a normalised 9-digit Greek ΑΦΜ.

    Algorithm: each of the first 8 digits is weighted by 2^(8-i); the
    weighted sum mod 11 mod 10 must equal the 9th (check) digit.
    """
    digits = value.strip()
    if len(digits) != 9 or not digits.isdigit():
        return False
    if digits == "000000000":
        return False
    total = sum(int(digits[i]) * (2 ** (8 - i)) for i in range(8))
    return total % 11 % 10 == int(digits[8])


def normalise_greek_vat(value: str) -> str:
    """Strip an optional ``EL`` / ``GR`` prefix and surrounding whitespace,
    enforce the 9-digit Greek ΑΦΜ format, and verify its checksum.

    Raises DRF :class:`~rest_framework.exceptions.ValidationError` with:
    - ``code="vat_id_invalid_format"`` when the cleaned value is not 9 ASCII
      digits;
    - ``code="vat_id_invalid"`` when the 9-digit value fails the checksum.
    """
    cleaned = value.strip().upper()
    if cleaned.startswith(("EL", "GR")):
        cleaned = cleaned[2:].strip()
    if not cleaned.isascii() or not cleaned.isdigit() or len(cleaned) != 9:
        raise DRFValidationError(
            _(
                "Greek ΑΦΜ must be exactly 9 digits "
                "(optionally prefixed with EL or GR)."
            ),
            code="vat_id_invalid_format",
        )
    if not is_valid_greek_vat(cleaned):
        raise DRFValidationError(
            _("Enter a valid Greek VAT number (ΑΦΜ)."),
            code="vat_id_invalid",
        )
    return cleaned


def validate_greek_vat(value: str) -> None:
    if not is_valid_greek_vat(value):
        raise ValidationError(
            _("Enter a valid Greek VAT number (ΑΦΜ)."),
            code="invalid_greek_vat",
        )
