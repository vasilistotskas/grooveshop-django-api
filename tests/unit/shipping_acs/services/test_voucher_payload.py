"""The ``ACS_Create_Voucher`` parameters: weight, postcode, phone and
the delivery notes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from country.address import NO_STREET_NUMBER
from country.factories import CountryFactory
from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from pay_way.factories import PayWayFactory
from shipping.services import (
    DELIVERY_NOTES_MAX_LEN,
    DELIVERY_NOTES_SEPARATOR,
    CourierNotes,
    sanitize_delivery_notes,
)
from shipping_acs.exceptions import AcsAPIError, AcsRetryableError
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.services.common import (
    kg_from_grams,
    normalize_phone_for_acs,
    zipcode_for_acs,
)
from shipping_acs.services.minting import AcsVoucherMinting
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Weight helper
# ---------------------------------------------------------------------------


class TestKgFromGrams:
    """Output uses Greek-locale comma-decimal — see
    ``shipping_acs.services.common.kg_from_grams``."""

    def test_zero_or_none_clamps_to_minimum(self):
        assert kg_from_grams(None) == "0,5"
        assert kg_from_grams(0) == "0,5"

    def test_below_minimum_clamps_up(self):
        assert kg_from_grams(100) == "0,5"  # 0.1 kg → 0.5 floor

    def test_typical_grams_to_kg(self):
        assert kg_from_grams(2500) == "2,5"

    def test_excessive_weight_clamps_down(self):
        assert kg_from_grams(10**9) == "999,0"


# ---------------------------------------------------------------------------
# Field normalizers — locked after order 57 (2026-05-15) was rejected by ACS
# with "Error fill data error" because the customer's zipcode "848 00"
# (Greek convention) and PhoneNumberField's E.164 "+306989424342" were
# passed verbatim. ACS sample payload uses digits-only zipcode + bare
# 10-digit local phone.
# ---------------------------------------------------------------------------


class TestZipcodeForAcs:
    """A valid postcode goes out without its space; an invalid one is
    refused locally, naming the field.

    Prod order 316 (2026-09-24): four letters typed as the postcode were
    reduced to ``""`` by the old digits-only filter, and ACS answered
    the voucher with its generic "fill data error", which names nothing.
    """

    @staticmethod
    def _country(pattern=r"\d{3} ?\d{2}"):

        # Written after creation: the factory get-or-creates on
        # ``alpha_2``, which would ignore a pattern passed as a default.
        country = CountryFactory()
        country.postal_code_pattern = pattern
        country.save(update_fields=["postal_code_pattern"])
        return country

    @classmethod
    def _order(cls, zipcode, *, pattern=r"\d{3} ?\d{2}"):

        return SimpleNamespace(
            id=316, country=cls._country(pattern), zipcode=zipcode
        )

    def test_strips_the_space_from_a_valid_greek_postcode(self):
        assert zipcode_for_acs(self._order("848 00"), "GR") == "84800"

    def test_a_valid_postcode_passes_unchanged(self):
        assert zipcode_for_acs(self._order("17778"), "GR") == "17778"

    def test_letters_are_refused_naming_the_field(self):
        with pytest.raises(AcsAPIError) as exc_info:
            zipcode_for_acs(self._order("ΑΘΗΝ"), "GR")

        assert exc_info.value.alias == "ACS_Create_Voucher"
        assert "Recipient_Zipcode" in exc_info.value.error_message
        # Not retryable: nothing changes until someone edits the order.
        assert not isinstance(exc_info.value, AcsRetryableError)

    def test_blank_is_refused(self):
        with pytest.raises(AcsAPIError):
            zipcode_for_acs(self._order(""), "GR")

    def test_a_country_without_a_pattern_accepts_any_postcode(self):
        assert zipcode_for_acs(self._order("AB 12", pattern=""), "GR") == (
            "AB12"
        )

    def test_the_refusal_releases_the_claim_and_records_the_error(
        self, acs_client_mock
    ):
        """Refused before any ACS call: the row must be ready for
        "Issue ACS voucher now" the moment the order is corrected."""

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            pay_way=PayWayFactory(),
            country=self._country(),
            zipcode="ΑΘΗΝ",
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError):
            AcsVoucherMinting.create_voucher_for_order(order)

        assert acs_client_mock.last_create_payload is None
        shipment.refresh_from_db()
        assert "mint_started_at" not in shipment.metadata
        assert "Recipient_Zipcode" in shipment.metadata["last_error"]["error"]
        assert shipment.voucher_no is None


class TestNormalizePhoneForAcs:
    def test_strips_e164_country_code(self):
        assert normalize_phone_for_acs("+306989424342") == "6989424342"

    def test_strips_double_zero_country_code(self):
        assert normalize_phone_for_acs("00306989424342") == "6989424342"

    def test_local_format_unchanged(self):
        assert normalize_phone_for_acs("6989424342") == "6989424342"

    def test_blank_returns_empty(self):
        assert normalize_phone_for_acs("") == ""
        assert normalize_phone_for_acs(None) == ""

    def test_phonenumber_object_uses_national_number(self):
        # PhoneNumberField returns a phonenumbers.PhoneNumber whose
        # ``national_number`` is the canonical local-format integer.
        # We can't easily import phonenumbers here without adding a
        # dependency to the test setup, so simulate with a stub object.
        class _PhoneStub:
            national_number = 6989424342

        assert normalize_phone_for_acs(_PhoneStub()) == "6989424342"

    def test_ambiguous_length_left_untouched(self):
        # 30 prefix + 9 digits doesn't match the 10-digit local rule —
        # leave it so ACS rejects loudly instead of silently truncating.
        assert normalize_phone_for_acs("30123456789") == "30123456789"


# ---------------------------------------------------------------------------
# Payload builder — zipcode/phone flow from order → ACS
# ---------------------------------------------------------------------------


class TestBuildCreateVoucherParamsNormalizes:
    """End-to-end check that the normalizers are wired into the
    outbound ACS payload — guards against a future edit dropping
    them silently."""

    def test_normalizes_zipcode_and_phone_in_outgoing_payload(
        self, acs_client_mock
    ):

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            zipcode="848 00",
            phone="+306989424342",
        )
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert sent["Recipient_Zipcode"] == "84800"
        assert sent["Recipient_Phone"] == "6989424342"
        assert sent["Recipient_Cell_Phone"] == "6989424342"

    def test_a_missing_country_refuses_rather_than_defaults_to_gr(
        self, acs_client_mock
    ):
        """Order creation always requires a country, so a missing one
        here means pre-migration data (the FK is SET_NULL) — refused,
        never silently shipped as Greek. ACS is Greece-only today, but
        that must never be hardcoded here."""

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            country=None,
            region=None,
        )
        AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError) as excinfo:
            AcsVoucherMinting.create_voucher_for_order(order)

        assert str(order.id) in excinfo.value.error_message
        assert acs_client_mock.last_create_payload is None


# ---------------------------------------------------------------------------
# Delivery_Notes — site owner reported on 2026-05-16 that the checkout
# "παρατηρήσεις/σημειώσεις" field was not appearing on the courier
# voucher. The helper lives in shipping.services so BoxNow can reuse
# it; these tests lock both the normalisation and the wiring into
# the ACS payload.
# ---------------------------------------------------------------------------


class TestSanitizeDeliveryNotes:
    def test_collapses_whitespace_runs(self):

        assert (
            sanitize_delivery_notes("Ring   twice.\n\n  Leave\twith porter.")
            == "Ring twice. Leave with porter."
        )

    def test_blank_returns_empty(self):

        assert sanitize_delivery_notes("") == ""
        assert sanitize_delivery_notes(None) == ""

    def test_truncates_to_500_chars(self):

        long_note = "α" * 800
        assert len(sanitize_delivery_notes(long_note)) == DELIVERY_NOTES_MAX_LEN


class TestCourierNotes:
    """The address line 2 rides first in the notes, never cut (#641)."""

    def test_the_address_line_comes_first(self):

        assert (
            CourierNotes(
                address_line_2="Διαμ. 3,  2ος   όροφος",
                customer_notes="Χτυπήστε\nδύο φορές.",
            ).sent
            == "Διαμ. 3, 2ος όροφος | Χτυπήστε δύο φορές."
        )

    def test_the_floor_comes_before_the_address_line(self):

        assert (
            CourierNotes(
                floor="2ος όροφος",
                address_line_2="Διαμ. 3",
                customer_notes="Θυρωρός",
            ).sent
            == "2ος όροφος | Διαμ. 3 | Θυρωρός"
        )

    def test_the_floor_and_the_line_are_never_cut(self):

        sent = CourierNotes(
            floor="6ος όροφος +",
            address_line_2="β" * 255,
            customer_notes="α" * 800,
        ).sent

        assert len(sent) == DELIVERY_NOTES_MAX_LEN
        assert sent.startswith("6ος όροφος + | " + "β" * 255 + " | ")

    def test_either_alone_is_sent_alone(self):

        assert (
            CourierNotes(address_line_2="Διαμ. 3", customer_notes="").sent
            == "Διαμ. 3"
        )
        assert (
            CourierNotes(address_line_2="", customer_notes="Θυρωρός").sent
            == "Θυρωρός"
        )
        assert CourierNotes(address_line_2="", customer_notes="").sent == ""

    def test_the_customer_note_is_cut_first_to_the_limit(self):

        line = "β" * 255
        sent = CourierNotes(address_line_2=line, customer_notes="α" * 800).sent

        assert len(sent) == DELIVERY_NOTES_MAX_LEN
        assert sent.startswith(line + DELIVERY_NOTES_SEPARATOR)
        assert sent.endswith("α")

    def test_a_note_that_fits_is_kept_whole(self):

        line = "β" * 100
        room = (
            DELIVERY_NOTES_MAX_LEN - len(line) - len(DELIVERY_NOTES_SEPARATOR)
        )
        note = "α" * room

        assert CourierNotes(address_line_2=line, customer_notes=note).sent == (
            line + DELIVERY_NOTES_SEPARATOR + note
        )

    def test_the_customer_part_is_the_note_as_it_was_cut(self):
        """The customer's note as cut for the courier: what reached ACS,
        not a longer note cut again."""

        notes = CourierNotes(
            floor="2ος όροφος",
            address_line_2="β" * 120,
            customer_notes="α" * 480,
        )
        sent_note = notes.sent.split(DELIVERY_NOTES_SEPARATOR)[-1]

        assert notes.customer_part == sent_note
        assert len(sent_note) < 480

    def test_the_customer_part_of_a_note_alone_is_what_was_sent(self):

        notes = CourierNotes(address_line_2="", customer_notes="Θυρωρός")

        assert notes.customer_part == notes.sent


class TestDeliveryNotesInPayload:
    def test_customer_notes_lands_in_Delivery_Notes(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            # The floor rides in the notes too; none here.
            floor="",
            customer_notes="Χτυπήστε το κουδούνι 2  φορές.\nΘυρωρός.",
        )
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert (
            sent["Delivery_Notes"] == "Χτυπήστε το κουδούνι 2 φορές. Θυρωρός."
        )

    def test_the_address_line_2_rides_ahead_of_the_notes(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            # The floor rides in the notes too; none here.
            floor="",
            address_line_2="Διαμ. 3, 2ος όροφος",
            customer_notes="Θυρωρός.",
        )
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert sent["Delivery_Notes"] == "Διαμ. 3, 2ος όροφος | Θυρωρός."
        # ACS's ``Recipient_Address`` is the street alone.
        assert sent["Recipient_Address"] == order.street

    @pytest.mark.parametrize(
        ("floor", "label"),
        [
            ("BASEMENT", "Υπόγειο"),
            ("GROUND_FLOOR", "Ισόγειο"),
            ("FIRST_FLOOR", "1ος όροφος"),
            ("SECOND_FLOOR", "2ος όροφος"),
            ("THIRD_FLOOR", "3ος όροφος"),
            ("FOURTH_FLOOR", "4ος όροφος"),
            ("FIFTH_FLOOR", "5ος όροφος"),
            ("SIXTH_FLOOR_PLUS", "6ος όροφος +"),
        ],
    )
    def test_the_floor_rides_first_in_greek(
        self, acs_client_mock, floor, label
    ):
        """Until ``Recipient_Floor``'s format is known (an ACS stage
        voucher), the floor's label leads the free-text notes, whatever
        the voucher's language."""

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor=floor,
            address_line_2="Διαμ. 3",
            customer_notes="Θυρωρός.",
        )
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert sent["Delivery_Notes"] == f"{label} | Διαμ. 3 | Θυρωρός."
        assert "Recipient_Floor" not in sent

    def test_empty_customer_notes_sends_empty_string(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            # The floor rides in the notes too; none here.
            floor="",
            customer_notes="",
        )
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)
        assert acs_client_mock.last_create_payload["Delivery_Notes"] == ""

    def test_create_request_envelope_persisted_on_success(
        self, acs_client_mock
    ):
        """``metadata['create_request']`` mirrors the operational subset
        of the ACS payload so future "did we send X?" audits don't
        need to re-run the builder. Also locks the PII exclusion —
        recipient name/address/phone/email MUST NOT be on the row."""

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="",
            customer_notes="Χτυπήστε το κουδούνι 2 φορές.",
        )
        AcsShipmentFactory(order=order)

        result = AcsVoucherMinting.create_voucher_for_order(order)
        # Verify against the DB row, not the in-memory mutation, so a
        # JSONField round-trip regression would be caught.
        result.refresh_from_db()

        envelope = result.metadata["create_request"]
        assert envelope["Delivery_Notes"] == "Χτυπήστε το κουδούνι 2 φορές."
        # Operational routing fields are present (these drove the
        # owner's "wrong COD / wrong locker / wrong country" class
        # of audit too).
        assert "Charge_Type" in envelope
        assert "Weight" in envelope
        assert "Recipient_Country" in envelope
        # PII MUST NOT leak into shipment.metadata — gdpr.py only
        # scrubs Order columns, not shipment JSON.
        for forbidden in (
            "Recipient_Name",
            "Recipient_Address",
            "Recipient_Address_Number",
            "Recipient_Region",
            "Recipient_Phone",
            "Recipient_Cell_Phone",
            "Recipient_Email",
            "Recipient_Zipcode",
        ):
            assert forbidden not in envelope, (
                f"PII leak in create_request envelope: {forbidden}"
            )

    def test_the_audit_copy_holds_no_address_line_2(self, acs_client_mock):
        """The voucher's notes carry the floor and the address line 2; the
        audit copy on ``shipment.metadata`` holds neither, as it holds no
        recipient address. It keeps the customer's note."""

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="SECOND_FLOOR",
            address_line_2="Διαμ. 3",
            customer_notes="Θυρωρός.",
        )
        AcsShipmentFactory(order=order)

        result = AcsVoucherMinting.create_voucher_for_order(order)
        result.refresh_from_db()

        sent = acs_client_mock.last_create_payload
        assert sent["Delivery_Notes"] == "2ος όροφος | Διαμ. 3 | Θυρωρός."
        envelope = result.metadata["create_request"]
        assert envelope["Delivery_Notes"] == "Θυρωρός."
        assert "Διαμ. 3" not in str(result.metadata)
        assert "όροφος" not in str(result.metadata)

    def test_the_audit_copy_records_the_note_as_it_was_cut(
        self, acs_client_mock
    ):
        """A note cut to make room for the floor and the address line is
        recorded as ACS received it, not cut again for the shorter copy."""

        line = "β" * 120
        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="SECOND_FLOOR",
            address_line_2=line,
            customer_notes="α" * 480,
        )
        AcsShipmentFactory(order=order)

        result = AcsVoucherMinting.create_voucher_for_order(order)
        result.refresh_from_db()

        sent = acs_client_mock.last_create_payload["Delivery_Notes"]
        recorded = result.metadata["create_request"]["Delivery_Notes"]
        assert recorded == sent.split(DELIVERY_NOTES_SEPARATOR)[-1]
        assert sent.endswith(recorded)
        assert len(recorded) < 480

    def test_a_floor_outside_the_choices_issues_the_voucher(
        self, acs_client_mock
    ):

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            customer_notes="Θυρωρός.",
        )

        Order.objects.filter(pk=order.pk).update(floor="ROOF")
        order.refresh_from_db()
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)

        assert acs_client_mock.last_create_payload["Delivery_Notes"] == (
            "Θυρωρός."
        )

    def test_success_clears_stale_last_error(self, acs_client_mock):
        """A retry after a prior failed mint must wipe ``last_error`` so
        ops looking at the row don't mistake a stale error for the
        current state. Mirrors the BoxNow success path."""

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(order=order)
        # Seed a stale error from a "prior failed attempt".
        shipment.metadata = {
            "last_error": {
                "occurred_at": "2026-05-17T00:00:00+00:00",
                "error": "Error fill data error",
                "request_params": {"Delivery_Notes": "stale"},
                "response": None,
            }
        }
        shipment.save(update_fields=["metadata"])

        result = AcsVoucherMinting.create_voucher_for_order(order)
        result.refresh_from_db()

        assert "last_error" not in result.metadata
        assert "create_request" in result.metadata


class TestAStreetWithoutANumber:
    def test_the_courier_reads_the_words(self, acs_client_mock):
        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="",
            street="Πλατεία Χωριού",
            street_number=NO_STREET_NUMBER,
        )
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert sent["Recipient_Address_Number"] == NO_STREET_NUMBER


class TestTheOrderTheRequestIsBuiltFrom:
    """The request carries the order as it is under the lock, never the copy
    the caller read before waiting for it (#1105)."""

    def test_an_edit_committed_while_the_mint_waited_is_what_is_sent(
        self, acs_client_mock
    ):
        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="",
            street="Old Street",
            street_number="1",
            customer_notes="Old note",
        )
        shipment = AcsShipmentFactory(order=order)
        # The task read the order, then a staff edit committed.
        stale = Order.objects.get(pk=order.pk)
        Order.objects.filter(pk=order.pk).update(
            street="New Street", street_number="9", customer_notes="New note"
        )

        AcsVoucherMinting.create_voucher_for_order(stale)

        sent = acs_client_mock.last_create_payload
        assert sent["Recipient_Address"] == "New Street"
        assert sent["Recipient_Address_Number"] == "9"
        shipment.refresh_from_db()
        # The audit record is scrubbed of the address; the note it keeps is
        # built from the order too.
        assert shipment.metadata["create_request"]["Delivery_Notes"] == (
            "New note"
        )
