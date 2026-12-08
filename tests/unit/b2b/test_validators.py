"""Greek ΑΦΜ checksum semantics.

The checksum is the only guard between checkout and an AADE rejection
at myDATA-submit time — a format-valid but checksum-invalid ΑΦΜ used to
pass the serializer and die at the worker.
"""

import pytest
from django.core.exceptions import ValidationError
from rest_framework.exceptions import ValidationError as DRFValidationError

from b2b.serializers import BusinessProfileWriteSerializer
from b2b.validators import (
    is_valid_greek_vat,
    normalise_greek_vat,
    validate_greek_vat,
)
from order.serializers.order_create import OrderCreateFromCartSerializer


class TestIsValidGreekVat:
    @pytest.mark.parametrize(
        "value",
        [
            "123456783",  # synthetic, checksum-valid
            "094014201",  # real-world format (OTE), checksum-valid
            "090000045",
        ],
    )
    def test_valid_numbers(self, value):
        assert is_valid_greek_vat(value) is True

    @pytest.mark.parametrize(
        "value",
        [
            "123456789",  # bad check digit
            "094014200",  # off by one
            "12345678",  # too short
            "1234567890",  # too long
            "12345678A",  # non-digit
            "",
            "000000000",  # degenerate all-zero (checksum trivially passes)
        ],
    )
    def test_invalid_numbers(self, value):
        assert is_valid_greek_vat(value) is False

    def test_whitespace_is_tolerated(self):
        assert is_valid_greek_vat(" 123456783 ") is True

    def test_prefix_is_not_tolerated(self):
        # Normalisation (EL/GR stripping) is the serializer's job — the
        # checksum expects the bare 9-digit form.
        assert is_valid_greek_vat("EL123456783") is False


class TestValidateGreekVat:
    def test_raises_for_invalid(self):
        with pytest.raises(ValidationError):
            validate_greek_vat("123456789")

    def test_passes_for_valid(self):
        validate_greek_vat("123456783")


class TestNormaliseGreekVat:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("123456783", "123456783"),
            (" 123456783 ", "123456783"),
            ("EL123456783", "123456783"),
            ("el 123456783", "123456783"),
            ("GR 123456783 ", "123456783"),
        ],
    )
    def test_valid_inputs_normalise_to_nine_digits(self, raw, expected):
        assert normalise_greek_vat(raw) == expected

    @pytest.mark.parametrize(
        "raw", ["12345", "12345678A", "EL1234", "1234567890"]
    )
    def test_malformed_raises_vat_id_invalid_format(self, raw):
        with pytest.raises(DRFValidationError) as exc_info:
            normalise_greek_vat(raw)
        assert exc_info.value.get_codes() == ["vat_id_invalid_format"]

    @pytest.mark.parametrize("raw", ["123456789", "EL123456789", "000000000"])
    def test_bad_checksum_raises_vat_id_invalid(self, raw):
        with pytest.raises(DRFValidationError) as exc_info:
            normalise_greek_vat(raw)
        assert exc_info.value.get_codes() == ["vat_id_invalid"]


class TestSharedVatSerializerContract:
    """#935 Imp2: B2B profile and order serializers use the same ΑΦΜ
    normaliser and return identical error codes for the same inputs."""

    @staticmethod
    def _b2b_validate(raw: str):
        serializer = BusinessProfileWriteSerializer(
            data={
                "company_name": "Acme IKE",
                "vat_id": raw,
                "tax_office": "A Athens",
                "activity": "Retail",
            }
        )
        if serializer.is_valid():
            return ("ok", serializer.validated_data["vat_id"])
        return ("err", serializer.errors["vat_id"][0].code)

    @staticmethod
    def _order_validate(raw: str):
        serializer = OrderCreateFromCartSerializer()
        try:
            return ("ok", serializer.validate_billing_vat_id(raw))
        except DRFValidationError as exc:
            codes = exc.get_codes()
            return ("err", codes[0] if isinstance(codes, list) else codes)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("12345", ("err", "vat_id_invalid_format")),
            ("12345678A", ("err", "vat_id_invalid_format")),
            ("123456789", ("err", "vat_id_invalid")),
            ("EL123456789", ("err", "vat_id_invalid")),
            (" el 123456783 ", ("ok", "123456783")),
            ("GR123456783", ("ok", "123456783")),
        ],
    )
    def test_both_serializers_agree(self, raw, expected):
        assert self._b2b_validate(raw) == expected
        assert self._order_validate(raw) == expected
