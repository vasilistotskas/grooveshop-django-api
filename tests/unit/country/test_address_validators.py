"""``country.address``: the delivery-address rules.

Prod order #316 (webside, ACS home delivery) was placed with street
"1", street number "70300" (a Greek postcode) and a 4-character
non-numeric postcode, and ACS rejected the voucher. Each rule here is
aimed at one of those mix-ups.
"""

from __future__ import annotations

import importlib
import unicodedata

import pytest
from django.core.exceptions import ValidationError

from country.address import (
    address_errors,
    normalize_postcode,
    postcode_matches,
    split_street_line,
    validate_postal_code_pattern,
)
from country.models import Country
from region.models import Region

pytestmark = pytest.mark.assert_english

SEED = importlib.import_module(
    "country.migrations.0011_country_postal_code_format"
)


def _country(alpha_2: str) -> Country:
    pattern, example = SEED.GOOGLE_POSTAL_FORMATS[alpha_2]
    return Country(
        alpha_2=alpha_2,
        postal_code_pattern=pattern,
        postal_code_example=example,
    )


GREECE = _country("GR")
CYPRUS = _country("CY")
UK = _country("GB")
NO_FORMAT = Country(alpha_2="ZZ")
# Unsaved is enough — ``region.country_id`` is a plain attribute read,
# never a query, and every GREECE-based test below only needs a region
# that genuinely belongs to GR to stay error-free now that a country
# with any seeded Region rows (GR has 12, from
# ``src/region/migrations/0009_seed_default_regions.py``) requires one.
ATTICA = Region(alpha="GR-A1", country_id="GR")


class TestNormalizePostcode:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("70300", "70300"),
            (" 703  00 ", "703 00"),
            ("703\t00", "703 00"),
            ("sw1a 1aa", "SW1A 1AA"),
            ("   ", ""),
        ],
    )
    def test_trims_upper_cases_and_collapses_spaces(self, raw, expected):
        assert normalize_postcode(raw) == expected


class TestPostcodeMatches:
    @pytest.mark.parametrize("value", ["70300", "703 00", " 703  00 "])
    def test_accepts_greek_postcodes_with_or_without_the_space(self, value):
        assert postcode_matches(GREECE, value)

    @pytest.mark.parametrize("value", ["ΑΒΓΔ", "7030", "703000", "", "   "])
    def test_rejects_what_is_not_a_greek_postcode(self, value):
        assert not postcode_matches(GREECE, value)

    def test_cyprus_is_four_digits(self):
        assert postcode_matches(CYPRUS, "2008")
        assert not postcode_matches(CYPRUS, "20080")

    def test_uk_is_case_insensitive(self):
        assert postcode_matches(UK, "sw1a 1aa")

    def test_a_country_without_a_format_accepts_any_non_empty_value(self):
        assert postcode_matches(NO_FORMAT, "anything")
        assert not postcode_matches(NO_FORMAT, "")

    @pytest.mark.parametrize(
        ("alpha_2", "fmt"), sorted(SEED.GOOGLE_POSTAL_FORMATS.items())
    )
    def test_every_seeded_example_matches_its_own_pattern(self, alpha_2, fmt):
        """The seed and the normaliser agree for every country: Google's
        own example, as a shopper would type it, is accepted."""
        assert postcode_matches(_country(alpha_2), fmt[1])


class TestAddressErrors:
    # A country-with-regions check (below) is a real query
    # (``country.regions.exists()``) whenever ``region`` is omitted —
    # every test in this class needs DB access now, even the ones
    # whose own assertions have nothing to do with regions.
    pytestmark = pytest.mark.django_db

    def test_order_316_is_rejected_on_all_three_fields(self):
        errors = address_errors(
            country=GREECE,
            street="1",
            street_number="70300",
            zipcode="ΑΒΓΔ",
            region=ATTICA,
        )

        assert set(errors) == {"street", "street_number", "zipcode"}
        assert "151 24" in str(errors["zipcode"][0])

    def test_a_correct_greek_address_passes(self):
        assert (
            address_errors(
                country=GREECE,
                street="Εγνατίας",
                street_number="12Α",
                zipcode="546 22",
                region=ATTICA,
            )
            == {}
        )

    @pytest.mark.parametrize("street_number", ["1", "12", "154", "12-14"])
    def test_ordinary_street_numbers_pass(self, street_number):
        errors = address_errors(
            country=GREECE,
            street="Εγνατίας",
            street_number=street_number,
            zipcode="54622",
            region=ATTICA,
        )
        assert "street_number" not in errors

    def test_a_street_number_that_is_a_postcode_is_flagged(self):
        errors = address_errors(
            country=GREECE,
            street="Εγνατίας",
            street_number="703 00",
            zipcode="54622",
            region=ATTICA,
        )
        assert set(errors) == {"street_number"}

    def test_a_country_without_a_format_only_checks_the_street(self):
        errors = address_errors(
            country=NO_FORMAT,
            street="Main Street",
            street_number="70300",
            zipcode="whatever",
        )
        assert errors == {}

    def test_the_generic_message_when_the_country_has_no_example(self):
        country = Country(alpha_2="ZZ", postal_code_pattern=r"\d{5}")
        errors = address_errors(
            country=country, street="Main", street_number="1", zipcode="x"
        )
        assert str(errors["zipcode"][0]) == "Enter a valid postcode."

    def test_a_region_is_required_when_the_country_has_any(self):
        """GR has 12 real seeded districts — omitting one is now a
        genuine error, not silently accepted."""
        errors = address_errors(
            country=GREECE,
            street="Εγνατίας",
            street_number="12",
            zipcode="546 22",
        )
        assert set(errors) == {"region"}

    def test_no_region_required_when_the_country_has_none(self):
        """``NO_FORMAT`` ("ZZ") is not a real, seeded country — it has
        no Region rows, so omitting one is fine."""
        errors = address_errors(
            country=NO_FORMAT,
            street="Main Street",
            street_number="1",
            zipcode="whatever",
        )
        assert errors == {}

    def test_a_region_belonging_to_a_different_country_is_rejected(self):
        cyprus_region = Region(alpha="CY-01", country_id="CY")
        errors = address_errors(
            country=GREECE,
            street="Εγνατίας",
            street_number="12",
            zipcode="546 22",
            region=cyprus_region,
        )
        assert set(errors) == {"region"}


class TestValidatePostalCodePattern:
    """The storefront applies the same pattern as a JavaScript ``RegExp``
    (``shared/utils/postalCode.ts``, no ``u`` flag), so a stored pattern
    must mean the same in both engines. Python accepts syntax JavaScript
    rejects or reads differently; the validator admits only the portable
    subset."""

    def test_accepts_a_compilable_pattern(self):
        validate_postal_code_pattern(r"\d{3} ?\d{2}")

    @pytest.mark.parametrize(
        ("alpha_2", "fmt"), sorted(SEED.GOOGLE_POSTAL_FORMATS.items())
    )
    def test_accepts_every_seeded_pattern(self, alpha_2, fmt):
        validate_postal_code_pattern(fmt[0])

    @pytest.mark.parametrize(
        "pattern",
        [
            r"[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}",
            r"(?:AI-)?2640",
            r"^\d{5}$",
            r"\d{4}(?:-\d{3})?|\d{2}\.\d{3}",
            r"[^0]\d{4}",
            r"\d{2,}",
            r"(\d)\1\d",
            r"\d{3}(?=\d)\d",
            r"(?<=K)\d{2}",
        ],
    )
    def test_accepts_portable_syntax(self, pattern):
        validate_postal_code_pattern(pattern)

    @pytest.mark.parametrize(
        ("pattern", "why"),
        [
            ("(", "does not compile anywhere"),
            (r"(?P<area>\d{2})\d{3}", "a Python-only named group"),
            (r"(?<area>\d{2})\d{3}", "a named group Python reads differently"),
            (r"(?i)[a-z]\d", "an inline flag JavaScript rejects"),
            (r"\A\d{5}\Z", "string anchors JavaScript reads as letters"),
            (r"\d{,3}", "an open lower bound JavaScript reads literally"),
            (r"\d++", "a possessive quantifier"),
            (r"(?>\d)\d", "an atomic group"),
            (r"(?#area)\d{5}", "a Python comment group"),
            (r"[[:digit:]]{5}", "a POSIX class"),
            (r"\N{DIGIT ZERO}\d", "a named Unicode escape"),
            (r"\d{5", "an unclosed brace JavaScript reads literally"),
        ],
    )
    def test_rejects_syntax_the_storefront_reads_differently(
        self, pattern, why
    ):
        with pytest.raises(ValidationError):
            validate_postal_code_pattern(pattern)


NBSP = "\u00a0"
NARROW_NBSP = "\u202f"


class TestSplitStreetLine:
    """One street line, the number after the street (#641). Every input of
    both independent reviews of #766 is a case here: a valid line splits
    exactly, an ambiguous one is refused (``street_number_missing``)."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("Ερμού 12", ("Ερμού", "12")),
            ("Ερμού 12Α", ("Ερμού", "12Α")),
            ("Λεωφόρος Κηφισίας 123Α", ("Λεωφόρος Κηφισίας", "123Α")),
            ("Ermou 12b", ("Ermou", "12b")),
            ("Ερμού, 12", ("Ερμού", "12")),
            ("  Ερμού   12 ", ("Ερμού", "12")),
            ("ΕΡΜΟΥ 12", ("ΕΡΜΟΥ", "12")),
            ("Ιπποκράτους 33", ("Ιπποκράτους", "33")),
            ("Main St 12", ("Main St", "12")),
            # Ranges and slashes, with or without spaces, and the dashes a
            # phone types for "-".
            ("Ermou 12-14", ("Ermou", "12-14")),
            ("Ερμού 12 - 14", ("Ερμού", "12-14")),
            ("Κηφισίας 12 - 14", ("Κηφισίας", "12-14")),
            ("Ερμού 12\u201314", ("Ερμού", "12-14")),
            ("Ερμού 12\u201414", ("Ερμού", "12-14")),
            ("Ermou 12/3", ("Ermou", "12/3")),
            ("Ermou 12 / 3", ("Ermou", "12/3")),
            # Unicode spaces and decomposed accents are normalised first,
            # and the street comes back in NFC.
            (f"Ερμού{NBSP}12", ("Ερμού", "12")),
            (f"Ερμού{NARROW_NBSP}12", ("Ερμού", "12")),
            (unicodedata.normalize("NFD", "Ερμού 12"), ("Ερμού", "12")),
            # Abbreviations, apostrophes and hyphens inside the name.
            ("Λεωφ. Κηφισίας 12", ("Λεωφ. Κηφισίας", "12")),
            ("Αγ. Παρασκευής 5", ("Αγ. Παρασκευής", "5")),
            ("Main St. 12", ("Main St.", "12")),
            ("Γ' Σεπτεμβρίου 12", ("Γ' Σεπτεμβρίου", "12")),
            (
                "Παπαδιαμάντη-Καραϊσκάκη 7",
                ("Παπαδιαμάντη-Καραϊσκάκη", "7"),
            ),
            # A date that names the street, with or without its ordinal
            # ending, and after a street-type word.
            ("28ης Οκτωβρίου 15", ("28ης Οκτωβρίου", "15")),
            ("28η Οκτωβρίου 15", ("28η Οκτωβρίου", "15")),
            ("28 Οκτωβρίου 15", ("28 Οκτωβρίου", "15")),
            ("25ης Μαρτίου 3", ("25ης Μαρτίου", "3")),
            ("Οδός 1ης Μαΐου 3", ("Οδός 1ης Μαΐου", "3")),
            ("Οδός 25ης Μαρτίου 3", ("Οδός 25ης Μαρτίου", "3")),
            ("28ΗΣ ΟΚΤΩΒΡΙΟΥ 15", ("28ΗΣ ΟΚΤΩΒΡΙΟΥ", "15")),
            # A word that only says "number" is dropped from the street.
            ("Ερμού Νο 12", ("Ερμού", "12")),
            ("Ερμού αριθμός 12", ("Ερμού", "12")),
            ("Ερμού αρ. 12", ("Ερμού", "12")),
            ("Ερμού No. 12", ("Ερμού", "12")),
            ("Ermou nr 12", ("Ermou", "12")),
            # A number that is a part of the name (#1289), the storefront's
            # cases (``streetNumber.spec.ts``).
            (
                "Λεωφόρος 62 Μαρτύρων 100",
                ("Λεωφόρος 62 Μαρτύρων", "100"),
            ),
            ("40 Εκκλησιών 5", ("40 Εκκλησιών", "5")),
            ("2ας Μεραρχίας 14", ("2ας Μεραρχίας", "14")),
            ("Οδός 5ου Συντάγματος 3", ("Οδός 5ου Συντάγματος", "3")),
            ("17 Νοέμβρη 9", ("17 Νοέμβρη", "9")),
            ("Πλατεία 1821 5", ("Πλατεία 1821", "5")),
            # A letter written apart from its number.
            ("Ερμού 12 Α", ("Ερμού", "12 Α")),
            # A street whose name ends in a kind of street.
            ("Ιερά Οδός 265", ("Ιερά Οδός", "265")),
            ("ΙΕΡΑ ΟΔΟΣ 28", ("ΙΕΡΑ ΟΔΟΣ", "28")),
            ("Iera Odos 10", ("Iera Odos", "10")),
        ],
    )
    def test_splits_the_trailing_number(self, line, expected):
        assert split_street_line(line) == expected

    @pytest.mark.parametrize(
        "line",
        [
            "Ερμού",
            "",
            "12",
            "12 14",
            # A number written first is never read.
            "12 Main Street",
            "12 Main St",
            # A date with no house number after it, and no day 32.
            "28 Οκτωβρίου",
            "32 Οκτωβρίου 5",
            # Text after the number, and a comma anywhere but right
            # before it.
            "Ερμού 12, όροφος 3",
            "Εγνατίας 12, 546 22",
            "Ερμού, Αθήνα 12",
            # A number in the street that is not a date's day.
            "Ερμού 12Α 3",
            "Ερμού 12ος 3",
            "Αρτέμιδος 2 και Κοσμά Αιτωλού 3",
            # A dangling separator before the number.
            "Ερμού - 12",
            "Ερμού / 12",
            # Digits other than 0-9: the postcode guard reads ASCII alone.
            "Ερμού \u0661\u0662",
            "Ερμού \uff11\uff12",
            # A suffix that is alphanumeric but not a letter.
            "Ερμού 12\u00b2",
        ],
    )
    def test_refuses_a_line_it_would_have_to_guess(self, line):
        assert split_street_line(line) is None

    @pytest.mark.parametrize(
        "line",
        [
            # The second review's High: a floor or flat number, no house
            # number. Each marker word, accent- and case-insensitively.
            "Ερμού, όροφος 3",
            "Ερμού όροφος 3",
            "Ερμού ΟΡΟΦΟΣ 3",
            "Ερμού οροφ. 2",
            "Ερμού ορ. 3",
            "Ερμού ισόγειο 1",
            "Ερμού διαμέρισμα 5",
            "Ερμού διαμ. 4",
            "Ερμού ημιόροφος 2",
            "Ermou Floor 3",
            "Ερμού υπόγειο 1",
            "Ερμού κτίριο 3",
            "Ερμού κτ. 3",
            "Ερμού πόρτα 3",
            "Ερμού κουδούνι 4",
            "Ερμού κουδ. 4",
            "Ερμού γραφείο 3",
            "Ερμού γραφ. 3",
            "Ermou door 3",
            "Ermou fl. 3",
            "Ermou Apt 4",
            "Ermou apartment 7",
            "Ermou Unit 2",
            "Ermou Suite 4",
            "Ermou flat 2",
            # A floor word with the house number before it.
            "Ερμού 3ος όροφος 12",
        ],
    )
    def test_refuses_a_floor_or_a_flat(self, line):
        assert split_street_line(line) is None

    @pytest.mark.parametrize(
        "line",
        [
            # What the storefront refuses to split (``streetNumber.spec.ts``):
            # one table on both sides.
            "3is Septemvriou",
            "12 rue de Rivoli",
            "Ηρώων 1940",
            "Plateia 1821",
            "Ερμού 54621",
            "Ερμού 546 21",
            "546 21",
            "Ερμού 12, 546 21",
            "Ερμού 12, Αθήνα 10563",
            "3. 12",
            "Οδός 25",
            "ΛΕΩΦΌΡΟΣ 62",
            "Πλατεία 3",
            "Ερμού Πάροδος 3",
            "Παλαιά Εθνική Οδός Αθηνών Κορίνθου χλμ. 12",
            "Τ.Θ. 40",
            "PO Box 40",
            "Ερμού 12 όροφος 3",
            "Ερμού 12 ορ. 3",
            "Ερμού 12 όροφος Β 3",
            "Ερμού 12 ημιώροφος 1",
            "Ερμού 12 υπόγειο 1",
            "Ermou 12 fl 3",
            "Ermou 12 ap. 3",
            "Ermou ap. 3",
            "Ερμού 12 κτ. 3",
            "Ερμού 12 γραφ. 3",
            "Ερμού 12 κουδούνι 4",
            "Ερμού 12 πόρτα 3",
            "Ermou 12 door 3",
            "Ερμού κτίριο Β 3",
            "Ερμού 12 Θεσσαλονίκη 5",
            "12 Main St 3",
            "12 Ερμού 3",
            "Οδός 12 Ερμού 3",
            "Οδός 25 7",
            "Πάροδος 3 12",
            "Ερμού 1234",
            "Ερμού 12ΑΒ",
            "Ερμού 12-14-16",
            "Ερμού Β12",
            "Ερμού 12, διαμ. 5",
            "Ermou 12 apt 5",
            "Ερμού 3ος",
            "Ερμού 12, κτίριο Β 3",
            "Ερμού 12 14",
            "Ερμού 12 Β 3",
            "Ερμού 12 Α 3 Β 5",
            "Ερμού 12 & Αιόλου 3",
            "Ερμού12",
            "Ερμού # 12",
            # A postcode, a semicolon before the number and a line with no
            # letter.
            "Εγνατίας 54622",
            "Ερμού; Αθήνα 12",
            "& 1821 40",
            # Letters written apart and the other spellings of a box.
            "Τ. Θ. 40",
            "Τ. Κ. 12",
            "Ο. Τ. 5",
            "PO-Box 40",
            "P.O.Box 40",
            "P.O. Box 40",
        ],
    )
    def test_refuses_what_the_storefront_refuses(self, line):
        assert split_street_line(line) is None
