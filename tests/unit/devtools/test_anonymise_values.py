"""The anonymiser's value generation, redaction and scanning, without a DB."""

from __future__ import annotations

import json
import uuid

import phonenumbers
import pytest
from django.apps import apps

from devtools.anonymise import engine, fakes, redaction, rules, scan
from devtools.anonymise.engine import Subject
from devtools.anonymise.rules import Kind

#: A run that replaced nothing elsewhere.
NOTHING = scan.Canaries()


def _subject(key: str = "user:7") -> Subject:
    return Subject(fakes.person(key), fakes.place("order.Order:9"))


def test_a_person_is_a_pure_function_of_its_key():
    assert fakes.person("user:1") == fakes.person("user:1")
    assert fakes.person("user:1") != fakes.person("user:2")


def test_emails_are_unique_per_key_and_undeliverable():
    emails = {fakes.person(f"user:{i}").email for i in range(2000)}

    assert len(emails) == 2000
    assert all(e.endswith("@staging.invalid") for e in emails)


def test_fake_phones_parse_as_valid_greek_mobiles():
    for i in range(50):
        parsed = phonenumbers.parse(fakes.person(f"user:{i}").phone)
        assert phonenumbers.is_valid_number(parsed)


def test_fake_vat_numbers_carry_a_valid_check_digit():
    for i in range(50):
        digits = [int(c) for c in fakes.place(f"p:{i}").vat_id]
        total = sum(d * 2 ** (8 - n) for n, d in enumerate(digits[:8]))
        assert len(digits) == 9
        assert digits[8] == total % 11 % 10


def test_json_keys_that_name_a_person_are_replaced_whatever_the_shape():
    subject = _subject()
    payload = {
        "Voucher_No": "7123456789",
        "create_request": {
            "Recipient_Name": "Real Person",
            "Recipient_Phone": "+306912345678",
            "Recipient_Address": "Ermou 5",
            "Recipient_Email": "real@example.gr",
            "Station_Origin": "TH",
            "items": [{"first_name": "Real", "carrier_name": "ACS"}],
        },
        "attempts": 2,
    }

    out = redaction.redact_json(payload, subject, NOTHING)

    request = out["create_request"]
    assert out["Voucher_No"] == "7123456789"
    assert out["attempts"] == 2
    assert request["Station_Origin"] == "TH"
    assert request["Recipient_Name"] == subject.person.full_name
    assert request["Recipient_Phone"] == subject.person.phone
    assert request["Recipient_Email"] == subject.person.email
    assert "Real" not in str(out)
    assert request["items"][0]["first_name"] == subject.person.first_name
    assert request["items"][0]["carrier_name"] == "ACS"


def test_a_receipts_movement_block_loses_the_buyer():
    """``Invoice.movement`` names the buyer to AADE, which requires it of a
    movement document (``order.accounting.movement.MovementParty``), and a
    home delivery's address: none of it reaches staging."""
    subject = _subject()
    address = {
        "street": "Real Street",
        "street_number": "717",
        "postal_code": "10563",
        "city": "Real City",
    }
    block = {
        "dispatch_date": "2026-11-20",
        "delivery": address,
        "recipient": {
            "name": "Real Person",
            "country": "GR",
            "address": address,
        },
        "goods": [{"item": 1, "rate": "24", "quantity": 2}],
    }

    out = redaction.redact_json(block, subject, NOTHING)

    assert "Real" not in str(out)
    assert "10563" not in str(out)
    assert "717" not in str(out)
    assert out["recipient"]["address"]["street_number"] == (
        subject.place.street_number
    )
    assert out["recipient"]["name"] == subject.person.full_name
    assert out["recipient"]["country"] == "GR"
    assert out["dispatch_date"] == "2026-11-20"
    assert out["goods"] == block["goods"]


def test_known_values_and_addresses_are_replaced_inside_any_string():
    subject = _subject()
    known = [("Real Person", subject.person.full_name)]

    out = redaction.redact_json(
        {"error": "bad request for real person <who@example.gr>"},
        subject,
        NOTHING,
        known,
    )

    assert "real person" not in out["error"].lower()
    assert "who@example.gr" not in out["error"]


def test_text_redaction_rewrites_phones_but_not_dates():
    subject = _subject()

    out = redaction.redact_text(
        "call +30 691 234 5678 or 6912345678 on 2026-10-17 12:30:00",
        subject,
        NOTHING,
    )

    assert out == (
        f"call {subject.person.phone} or {subject.person.phone} "
        "on 2026-10-17 12:30:00"
    )


@pytest.mark.parametrize(
    "raw_phone",
    [
        "694 123 4567",
        "6944-123-456",
        "210 1234567",
        "210-123-4567",
        "00306941234567",
        "0030 6941234567",
        "+30 694 123 4567",
        "+357 99 123456",
        "99123456",
        "99 123456",
        "22123456",
        "22-123456",
        "35799123456",
        "00357 99 123456",
        "(210) 123-4567",
        "69.41.23.45.67",
        "2310-23-45-67",
        "6944-12-34-56",
        "694/123/4567",
        "2310/234567",
        "694–123–4567",
        "(6941234567)",
        "(+30) 6941234567",
        "+(30) 6941234567",
    ],
)
def test_text_redaction_rewrites_phone_formats(raw_phone: str):
    subject = _subject()

    out = redaction.redact_text(f"call {raw_phone} please", subject, NOTHING)

    assert out == f"call {subject.person.phone} please"


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-06",
        "06/12/2026",
        "order #100245",
        "total 12.50",
        "1234567 EUR",
        "invoice 2101234",
        "SKU 210123456789",
        "on 2026-10-17 12:30:00",
        "21/10/2026 15:30",
        "17-10-2026 12:00",
        "voucher 7401573174",
        "IBAN GR16 0110 1250 0000 0001 2300 695",
        "AFM 123456789",
        "order 10024512",
        "ref 12345678",
        "20261017",
        "on 20261017 at 1530",
        "total 40012345 cents",
        "sku 31415926",
        "Ermou 30, 10563",
    ],
)
def test_text_redaction_leaves_non_phone_numbers_unchanged(text: str):
    subject = _subject()

    assert redaction.redact_text(text, subject, NOTHING) == text


def test_key_kinds():
    assert redaction.key_kind("Recipient_Name") is Kind.FULL_NAME
    assert redaction.key_kind("email") is Kind.EMAIL
    assert redaction.key_kind("ip") is Kind.IP
    assert redaction.key_kind("address_line_1") is Kind.STREET_LINE
    assert redaction.key_kind("street_number") is Kind.STREET_NUMBER
    assert redaction.key_kind("number") is None
    assert redaction.key_kind("invoice_number") is None
    assert redaction.key_kind("file_name") is None
    assert redaction.key_kind("voucher_no") is None


def test_the_scan_finds_a_surviving_original_in_any_shape():
    canaries = scan.Canaries()
    canaries.add_email("Real@Example.gr")
    canaries.add_phone("+30 691 234 5678")
    canaries.add_ip("203.0.113.9")
    canaries.add_name("Μαρία", "Παπαδοπούλου")

    text = (
        '{"to": "REAL@example.gr", "tel": "6912345678", "ip": "203.0.113.9",'
        ' "who": "ΠΑΠΑΔΟΠΟΥΛΟΥ ΜΑΡΙΑ"}'
    )

    assert set(scan._hits(text, canaries)) == {"email", "phone", "ip", "name"}
    assert not scan._hits("nothing personal here", canaries)


@pytest.mark.parametrize(
    ("original", "written"),
    [
        ("+30 691 234 5678", "6912345678"),
        ("+30 691 234 5678", "306912345678"),
        ("+357 99 123456", "99123456"),
        ("+357 99 123456", "99 123456"),
        ("+357 99 123456", "35799123456"),
        ("+357 99 123456", "+357-99-123456"),
        ("99123456", "+35799123456"),
        ("22123456", "+357 22 123456"),
    ],
)
def test_the_scan_compares_national_numbers_not_the_last_ten_digits(
    original: str, written: str
):
    canaries = scan.Canaries()
    canaries.add_phone(original)

    assert scan._hits(f"tel {written}", canaries) == {"phone": 1}


@pytest.mark.parametrize(
    "text",
    [
        "Ermou 10 6912345678",
        "12/05/2026 6912345678",
        "qty 2 6912345678",
        "2101234567 / 6912345678",
        "Ermou 10 99123456",
    ],
)
def test_the_scan_finds_a_phone_that_follows_another_digit_group(text: str):
    canaries = scan.Canaries()
    canaries.add_phone("+30 691 234 5678")
    canaries.add_phone("+357 99 123456")

    assert scan._hits(text, canaries) == {"phone": 1}


def test_the_scan_does_not_match_a_different_number_ending_the_same_way():
    canaries = scan.Canaries()
    canaries.add_phone("+357 99 123456")

    assert not scan._hits("tel 6999123456 and 22123456", canaries)


def test_the_scan_reads_a_phone_stored_as_a_json_number():
    canaries = scan.Canaries()
    canaries.add_phone("+30 691 234 5678")
    canaries.add_phone("+357 99 123456")

    assert scan._hits('{"a": 6912345678, "b": [99123456]}', canaries) == {
        "phone": 2
    }


def test_a_kept_phone_is_not_a_leak_in_any_written_form():
    canaries = scan.Canaries()
    canaries.add_phone("+357 99 123456")

    assert not canaries.without({"99123456"})
    assert canaries.phones


@pytest.mark.parametrize("written", ["691/234/5678", "691–234–5678"])
def test_the_scan_finds_a_phone_written_with_slashes_or_dashes(written: str):
    canaries = scan.Canaries()
    canaries.add_phone("+30 691 234 5678")

    assert scan._hits(f"tel {written}", canaries) == {"phone": 1}


def test_a_kept_value_is_not_a_leak():
    canaries = scan.Canaries()
    canaries.add_email("kept@example.gr")
    canaries.add_name("Μαρία", "Παπαδοπούλου")

    assert not canaries.without({"kept@example.gr", "Μαρία Παπαδοπούλου"})
    assert canaries.emails
    assert canaries.names


def test_only_a_value_that_can_hold_a_replaced_phone_is_parsed(monkeypatch):
    """Every row adds values: parsing each one took longer than a session may
    stay idle in its transaction."""
    canaries = scan.Canaries()
    canaries.add_phone("+357 99 123456")
    canaries.add_phone("+30 691 234 5678")
    parsed = []

    def national_numbers(text):
        parsed.append(text)
        return read(text)

    read = scan.national_numbers
    monkeypatch.setattr(scan, "national_numbers", national_numbers)

    rest = canaries.without(
        {
            "Μαρία Παπαδοπούλου",
            "maria.papa.1029384756@staging.invalid",
            "+306900000001",
            "7a1f0c9e-4c1d-4b7a-9d0e-1f2a3b4c5d6e",
            "tel. 99-12.34 56",
        }
    )

    assert set(parsed) == {"99-12.34 56", "tel. 99-12.34 56"}
    assert rest.phones == {"6912345678"}


def test_a_kept_phone_the_digit_check_cannot_read_is_still_searched_for():
    """Written in Arabic digits: it may refuse a run, never hide a leak."""
    canaries = scan.Canaries()
    canaries.add_phone("+30 691 234 5678")

    rest = canaries.without({"٦٩١٢٣٤٥٦٧٨"})

    assert rest.phones == {"6912345678"}


def test_a_kept_phone_split_by_a_line_break_is_not_searched_for():
    canaries = scan.Canaries()
    canaries.add_phone("+30 691 234 5678")

    assert not canaries.without({"tel\n691\n2345678"})


@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\t"])
@pytest.mark.parametrize("data_type", ["text", "jsonb"])
def test_the_scan_reads_across_and_after_a_line_break(
    line_break: str, data_type: str
):
    canaries = scan.Canaries()
    canaries.add_phone("+30 691 234 5678")
    canaries.add_email("maria@real.example")
    canaries.add_name("Μαρία", "Παπαδοπούλου")
    text = line_break.join(
        (
            "call",
            "691",
            "2345678",
            "maria@real.example",
            "Μαρία",
            "Παπαδοπούλου",
        )
    )
    if data_type == "jsonb":
        text = json.dumps({"note": text}, ensure_ascii=False)

    assert scan._hits(scan._readable(text, data_type), canaries) == {
        "phone": 1,
        "email": 1,
        "name": 1,
    }


def test_an_escaped_backslash_in_json_is_no_line_break():
    assert scan._readable(r'"C:\\new\nline"', "jsonb") == r'"C:\\new line"'


def test_a_three_word_name_is_found_by_its_adjacent_pair():
    canaries = scan.Canaries()
    canaries.add_name("Μαρία Άννα", "Παπαδοπούλου")

    assert scan._hits("Άννα Παπαδοπούλου", canaries) == {"name": 1}
    assert scan._hits("Παπαδοπούλου Μαρία", canaries) == {"name": 1}


def test_every_fake_fits_the_column_it_replaces():
    too_long = []
    for label, rule in rules.REGISTRY.items():
        if not isinstance(rule, rules.Scrub):
            continue
        model = apps.get_model(label)
        for name, spec in rule.fields.items():
            kind = spec.kind if isinstance(spec, rules.F) else spec
            limit = getattr(model._meta.get_field(name), "max_length", None)
            if kind in (*engine._REWRITTEN_KINDS, Kind.UUID) or not limit:
                continue
            original = (
                "7a1f0c9e-4c1d-4b7a-9d0e-1f2a3b4c5d6e"
                if kind is Kind.UUID
                else "attachment.pdf"
            )
            longest = max(
                len(
                    str(
                        engine._fake(
                            kind,
                            original,
                            f"{label}:{i}",
                            _subject(f"user:{i}"),
                            name,
                        )
                    )
                )
                for i in range(300)
            )
            if longest > limit:
                too_long.append(f"{label}.{name}: {longest} > {limit}")

    assert not too_long, too_long


def test_bearer_twins_differ_from_production_values_and_are_stable():
    original = uuid.uuid4()
    twin = fakes.remap_uuid(original)

    assert twin != original
    assert twin.version == 5
    assert fakes.remap_uuid(str(original)) == twin
    assert fakes.remap_uuid(twin) == twin
    code = fakes.remap_code("abcd1234efgh5678")
    assert code.startswith("STG-")
    assert fakes.remap_code("ABCD1234EFGH5678") == code
    assert fakes.remap_code(code) == code


def test_bearer_keys_in_json_are_replaced_with_the_rows_twin():
    cart = str(uuid.uuid4())
    out = redaction.redact_json(
        {"cart_snapshot": {"cart_uuid": cart}, "gift_card_code": "SECRET1"},
        _subject(),
        NOTHING,
    )

    assert out["cart_snapshot"]["cart_uuid"] == str(fakes.remap_uuid(cart))
    assert out["gift_card_code"] == fakes.remap_code("SECRET1")


def test_a_phone_under_an_unlisted_json_key_is_still_rewritten():
    subject = _subject()

    out = redaction.redact_json(
        {"contact": "+30 691 234 5678", "ref": "7123456789"}, subject, NOTHING
    )

    assert out["contact"] == subject.person.phone
    assert out["ref"] == "7123456789"


@pytest.mark.parametrize(
    "before",
    ["Ερμού 30", "10:30-12:30", "ΤΚ 11523 Αθήνα", "12/05/2026"],
)
def test_the_text_before_a_phone_is_kept(before: str):
    subject = _subject()

    out = redaction.redact_text(f"{before} 6941234567", subject, NOTHING)

    assert out == f"{before} {subject.person.phone}"


@pytest.mark.parametrize(
    "number", [6941234567, 306941234567, 99123456, 22123456, 35799123456]
)
def test_a_phone_stored_as_a_json_number_is_rewritten(number: int):
    subject = _subject()

    out = redaction.redact_json(
        {"contact": number, "nested": {"list": [number]}}, subject, NOTHING
    )

    assert out == {
        "contact": subject.person.phone,
        "nested": {"list": [subject.person.phone]},
    }


@pytest.mark.parametrize(
    "number",
    [
        True,
        False,
        0,
        2310,
        1234567,
        12345678,
        10024512,
        20261017,
        7401573174,
        1765000000,
        1765000000000,
        6941234567.0,
    ],
)
def test_a_json_number_that_is_not_a_phone_is_kept(number: object):
    subject = _subject()

    out = redaction.redact_json(
        {"ref": number, "items": [number]}, subject, NOTHING
    )

    assert out == {"ref": number, "items": [number]}
    assert type(out["ref"]) is type(number)


def test_two_phones_joined_by_a_hyphen_are_both_rewritten():
    subject = _subject()

    out = redaction.redact_text("6944123456-2101234567", subject, NOTHING)

    assert out == f"{subject.person.phone}-{subject.person.phone}"


def test_a_phone_beside_a_slash_date_is_rewritten_and_the_date_kept():
    subject = _subject()

    out = redaction.redact_text("2101234567 12/05/2026", subject, NOTHING)

    assert out == f"{subject.person.phone} 12/05/2026"


def _replaced_elsewhere(cart: str) -> scan.Canaries:
    """What a run replaced in rows other than the one being rewritten."""
    canaries = scan.Canaries()
    canaries.add_email("other@example.gr")
    canaries.add_phone("+30 691 234 5678")
    canaries.add_ip("203.0.113.9")
    canaries.add_name("Μαρία", "Παπαδοπούλου")
    canaries.add_token(cart)
    canaries.add_token("SECRETCODE1")
    return canaries


def test_a_text_loses_every_original_the_scan_would_find_in_it():
    subject = _subject()
    cart = "0b9f6c1e-4c1d-4b7a-9d0e-1f2a3b4c5d6e"
    canaries = _replaced_elsewhere(cart)
    text = (
        f"Reserved for {cart}, offline_{cart}, code SECRETCODE1, "
        "ΠΑΠΑΔΟΠΟΥΛΟΥ ΜΑΡΙΑ 6912345678 other@example.gr 203.0.113.9"
    )
    assert set(scan._hits(text, canaries)) == {
        "email",
        "phone",
        "ip",
        "name",
        "token",
    }

    out = redaction.redact_text(text, subject, canaries)

    twin = fakes.remap_uuid(cart)
    assert out == (
        f"Reserved for {twin}, offline_{twin}, "
        f"code {fakes.remap_code('SECRETCODE1')}, "
        f"{subject.person.full_name} {subject.person.phone} "
        f"{fakes.email_for('other@example.gr')} {fakes.FAKE_IP}"
    )
    assert not scan._hits(out, canaries)
    assert redaction.redact_text(out, subject, NOTHING) == out


def test_a_reference_changes_only_its_bearer_value():
    cart = "0b9f6c1e-4c1d-4b7a-9d0e-1f2a3b4c5d6e"
    canaries = _replaced_elsewhere(cart)

    assert redaction.redact_bearers(f"GIFTCARD_{cart}", canaries) == (
        f"GIFTCARD_{fakes.remap_uuid(cart)}"
    )
    assert redaction.redact_bearers("6912345678", canaries) == "6912345678"


def test_a_phone_shaped_run_of_digits_inside_a_uuid_is_kept():
    """``22345678`` is a valid Cypriot number; here it names a cart."""
    reference = "22345678-4c1d-4b7a-9d0e-1f2a3b4c5d6e"

    out = redaction.redact_text(
        f"cart {reference}, tel 22345678", _subject(), NOTHING
    )

    assert out == f"cart {reference}, tel {_subject().person.phone}"


@pytest.mark.parametrize(
    "key", ["recipient", "Parcel_Receiver", "Parcel_Sender", "Sender"]
)
def test_a_parcels_parties_are_people_without_a_name_in_the_key(key: str):
    assert redaction.key_kind(key) is Kind.FULL_NAME


def test_the_recipients_region_is_a_city_and_the_country_is_kept():
    assert redaction.key_kind("Recipient_Region") is Kind.CITY
    assert redaction.key_kind("Recipient_Country") is None


def test_a_kept_value_is_read_as_the_scan_reads_a_column():
    """A name in an address, and an address inside a longer text."""
    canaries = scan.Canaries()
    canaries.add_name("Nikos", "Pappas")
    canaries.add_email("dpo@example.gr")
    canaries.add_phone("+30 691 234 5678")

    assert not canaries.without(
        {"nikos.pappas@shop.example", "DPO: dpo@example.gr, tel 6912345678"}
    )


@pytest.mark.parametrize("dashes", [True, False])
@pytest.mark.parametrize("prefix", ["", "offline_"])
def test_a_bearer_uuid_is_found_and_replaced_without_its_dashes_too(
    dashes: bool, prefix: str
):
    original = uuid.uuid4()
    twin = fakes.remap_uuid(original)
    canaries = scan.Canaries()
    canaries.add_token(str(original))
    text = f"{prefix}{original if dashes else original.hex}"

    assert scan._hits(text, canaries) == {"token": 1}
    assert (
        redaction.redact_bearers(text, canaries)
        == f"{prefix}{twin if dashes else twin.hex}"
    )
