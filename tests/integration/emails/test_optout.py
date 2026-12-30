"""Opting out of marketing mail: the hash, the rows and the signed link."""

from __future__ import annotations

import hashlib
import hmac
import time
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core import signing

from emails import optout
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    EmailOptOut,
)
from emails.recipients import Recipient
from emails.registry import UnknownEmailType, registry
from emails.types import Kind, MarketingBasis
from tests.utils.emails import probe
from user.services.subscription import unsubscribe_by_mail

pytestmark = pytest.mark.django_db

ADDRESS = "Customer@Example.test"
MARKETING = "cart.checkout_abandoned"
OTHER_MARKETING = "product.restock_alert"
TRANSACTIONAL = "order.shipped"


@pytest.fixture(autouse=True)
def _store(bind_tenant_and_schema):
    bind_tenant_and_schema(SimpleNamespace(schema_name="acme"))


@pytest.fixture
def types(catalogue):
    return catalogue(
        probe(MARKETING, kind=Kind.MARKETING),
        probe(OTHER_MARKETING, kind=Kind.MARKETING),
        probe(TRANSACTIONAL),
    )


class TestAddressHash:
    def test_it_is_a_sha256_hex_digest(self):
        assert len(optout.address_hash(ADDRESS)) == 64

    def test_case_and_surrounding_space_do_not_matter(self):
        assert optout.address_hash("  customer@example.TEST ") == (
            optout.address_hash(ADDRESS)
        )

    def test_another_address_is_another_hash(self):
        assert optout.address_hash("other@example.test") != (
            optout.address_hash(ADDRESS)
        )

    def test_the_key_is_part_of_it(self, settings):
        before = optout.address_hash(ADDRESS)

        settings.EMAIL_HASH_KEY = "another key"

        assert optout.address_hash(ADDRESS) != before

    def test_it_does_not_contain_the_address(self):
        assert "example" not in optout.address_hash(ADDRESS)

    # Keys written by the releases that hashed ``address.strip().lower()``,
    # under this key: an opt-out stored then must be found now.
    @pytest.mark.parametrize(
        ("address", "stored_key"),
        [
            (
                "Customer@Example.test",
                "9afbdb86b1cd7ffe1c70e897f51990384a8f2a32c02d61c14d290fe4c1ad66fb",
            ),
            (
                "  buyer+Tag@SHOP.GR ",
                "079b5dd99251e087f2ed86d64e877a4dd32c3700a1d19c9a452398c65e2f44cf",
            ),
            (
                "o'neil.X_y-z@sub.Example.co.uk",
                "f5fabf63c15f501c1e090db91eefc2168eaadd396e74fa32025f0582f83e7b24",
            ),
            (
                f"name@{chr(0xC9)}xample.gr",
                "9b2c803d1d9fffb63215e468dcbe8c05fc85ee8a1c6d495cf7f5a1484fbeb98a",
            ),
            # Two capital sigmas in one domain: str.lower writes the one
            # before the hyphen final and the one before ".gr" not.
            (
                "name@ΝΕΟΣ-ΚΟΣΜΟΣ.gr",
                "380ef975e881a10b40cbaa8067ca10cd67846bcf77955971744daf5e922dd99c",
            ),
        ],
        ids=[
            "mixed-case",
            "space-and-plus",
            "punctuation",
            "idn-domain",
            "greek-sigma",
        ],
    )
    def test_a_stored_key_is_still_the_key(self, settings, address, stored_key):
        settings.EMAIL_HASH_KEY = "pinned-key"

        assert optout.address_hash(address) == stored_key

    def test_every_ascii_address_keys_as_it_did(self, settings):
        settings.EMAIL_HASH_KEY = "pinned-key"
        address = "".join(map(chr, range(33, 127))) + "@Example.TEST"

        assert (
            optout.address_hash(address)
            == hmac.new(
                b"pinned-key", address.lower().encode(), hashlib.sha256
            ).hexdigest()
        )

    @pytest.mark.parametrize("letter", [0x212A, 0x130], ids=["212A", "0130"])
    def test_another_letter_before_the_at_is_another_key(self, letter):
        other = f"{chr(letter)}@example.test"

        assert optout.address_hash(other) != optout.address_hash(other.lower())


class TestIsOptedOut:
    def test_a_row_for_the_type_opts_out_of_it_only(self, types):
        by_key = {t.key: t for t in types}
        optout.opt_out(ADDRESS, MARKETING, source=EmailOptOut.Source.LINK)

        assert optout.is_opted_out(ADDRESS, by_key[MARKETING]) is True
        assert optout.is_opted_out(ADDRESS, by_key[OTHER_MARKETING]) is False

    def test_the_star_row_opts_out_of_every_marketing_type(self, types):
        by_key = {t.key: t for t in types}
        optout.opt_out(
            ADDRESS, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.ACCOUNT
        )

        assert optout.is_opted_out(ADDRESS, by_key[MARKETING]) is True
        assert optout.is_opted_out(ADDRESS, by_key[OTHER_MARKETING]) is True

    def test_another_address_is_not_opted_out(self, types):
        optout.opt_out(ADDRESS, MARKETING, source=EmailOptOut.Source.LINK)

        assert optout.is_opted_out("other@example.test", types[0]) is False

    def test_a_row_never_stops_a_transactional_type(self, types):
        EmailOptOut.objects.create(
            address_hash=optout.address_hash(ADDRESS),
            type_key=TRANSACTIONAL,
            source=EmailOptOut.Source.STAFF,
        )
        EmailOptOut.objects.create(
            address_hash=optout.address_hash(ADDRESS),
            type_key=EVERY_MARKETING_TYPE,
            source=EmailOptOut.Source.STAFF,
        )

        assert optout.is_opted_out(ADDRESS, types[2]) is False


class TestRefusingMailSentWithoutConsent:
    @pytest.fixture
    def refused(self, catalogue):
        """An address that refused before one of the types existed."""
        optout.opt_out(
            ADDRESS,
            MARKETING_WITHOUT_CONSENT,
            source=EmailOptOut.Source.CHECKOUT,
        )
        catalogue(
            probe(
                "asked.for", kind=Kind.MARKETING, basis=MarketingBasis.CONSENT
            ),
            probe(
                "not.asked_for",
                kind=Kind.MARKETING,
                basis=MarketingBasis.EXISTING_CUSTOMER,
            ),
            probe(
                "added.later",
                kind=Kind.MARKETING,
                basis=MarketingBasis.EXISTING_CUSTOMER,
            ),
            probe(TRANSACTIONAL),
        )

    @pytest.mark.parametrize(
        ("key", "stopped"),
        [
            ("asked.for", False),
            ("not.asked_for", True),
            ("added.later", True),
            (TRANSACTIONAL, False),
        ],
    )
    def test_it_stops_every_type_nobody_asked_for(self, refused, key, stopped):
        assert optout.is_opted_out(ADDRESS, registry.get(key)) is stopped

    @pytest.mark.parametrize(
        ("consented", "stopped"), [(False, True), (True, False)]
    )
    def test_a_recipient_who_asked_for_the_mail_still_gets_it(
        self, refused, consented, stopped
    ):
        recipient = Recipient(ADDRESS, "en", consented=consented)

        assert (
            optout.is_declined_by(recipient, registry.get("not.asked_for"))
            is stopped
        )

    @pytest.mark.parametrize(
        "type_key", ["not.asked_for", EVERY_MARKETING_TYPE]
    )
    def test_consent_does_not_outlive_its_withdrawal(self, refused, type_key):
        optout.opt_out(ADDRESS, type_key, source=EmailOptOut.Source.LINK)

        assert optout.is_declined_by(
            Recipient(ADDRESS, "en", consented=True),
            registry.get("not.asked_for"),
        )

    @pytest.mark.assert_english
    def test_a_row_reads_as_what_it_stops(self, refused):
        covers = {
            key: EmailOptOut(type_key=key).covers
            for key in (
                EVERY_MARKETING_TYPE,
                MARKETING_WITHOUT_CONSENT,
                "asked.for",
                "left.the_catalogue",
            )
        }

        assert covers == {
            EVERY_MARKETING_TYPE: "Every marketing email",
            MARKETING_WITHOUT_CONSENT: (
                "Marketing emails the customer did not ask for"
            ),
            "asked.for": "Probe",
            "left.the_catalogue": "left.the_catalogue",
        }


class TestOptOut:
    def test_it_is_recorded_once(self, types):
        first = optout.opt_out(
            ADDRESS, MARKETING, source=EmailOptOut.Source.LINK
        )
        again = optout.opt_out(
            ADDRESS, MARKETING, source=EmailOptOut.Source.ONE_CLICK
        )

        assert first.pk == again.pk
        assert EmailOptOut.objects.count() == 1
        assert again.source == EmailOptOut.Source.LINK

    def test_the_table_holds_no_address(self, types):
        optout.opt_out(ADDRESS, MARKETING, source=EmailOptOut.Source.LINK)

        [row] = EmailOptOut.objects.values()

        assert "example" not in repr(row).lower()

    def test_a_type_that_takes_no_opt_out_is_refused(self, types):
        with pytest.raises(ValueError, match="no opt-out"):
            optout.opt_out(
                ADDRESS, TRANSACTIONAL, source=EmailOptOut.Source.LINK
            )

        assert not EmailOptOut.objects.exists()

    def test_an_unknown_type_is_refused(self, types):
        with pytest.raises(UnknownEmailType):
            optout.opt_out(ADDRESS, "no.such", source=EmailOptOut.Source.LINK)


def _follow(token, source):
    unsubscribe_by_mail(optout.read_token(token), source=source)


class TestToken:
    def test_it_carries_the_hash_and_the_type(self, types):
        token = optout.make_token(ADDRESS, MARKETING)

        claims = optout.read_token(token)

        assert claims == optout.TokenClaims(
            address_hash=optout.address_hash(ADDRESS), type_key=MARKETING
        )

    def test_it_does_not_carry_the_address(self, types):
        payload = signing.loads(
            optout.make_token(ADDRESS, MARKETING), salt=optout.TOKEN_SALT
        )

        assert "example" not in repr(payload).lower()

    def test_following_it_opts_the_address_out(self, types):
        token = optout.make_token(ADDRESS, MARKETING)

        _follow(token, EmailOptOut.Source.ONE_CLICK)

        assert optout.is_opted_out(ADDRESS, types[0]) is True
        assert EmailOptOut.objects.get().source == EmailOptOut.Source.ONE_CLICK

    def test_following_it_twice_is_one_row(self, types):
        token = optout.make_token(ADDRESS, MARKETING)

        _follow(token, EmailOptOut.Source.LINK)
        _follow(token, EmailOptOut.Source.LINK)

        assert EmailOptOut.objects.count() == 1

    def test_the_star_token_covers_every_marketing_type(self, types):
        _follow(
            optout.make_token(ADDRESS, EVERY_MARKETING_TYPE),
            EmailOptOut.Source.LINK,
        )

        assert optout.is_opted_out(ADDRESS, types[1]) is True

    def test_a_forged_token_is_refused(self, types):
        token = optout.make_token(ADDRESS, MARKETING)

        with pytest.raises(optout.InvalidToken):
            optout.read_token(token[:-2] + "xx")

    def test_a_token_signed_for_another_purpose_is_refused(self, types):
        token = signing.dumps(
            {"schema": "acme", "h": "x", "t": MARKETING},
            salt="user.unsubscribe",
        )

        with pytest.raises(optout.InvalidToken):
            optout.read_token(token)

    def test_an_expired_token_is_refused(self, types):
        token = optout.make_token(ADDRESS, MARKETING)
        later = time.time() + optout.TOKEN_MAX_AGE.total_seconds() + 60

        with (
            mock.patch("django.core.signing.time.time", return_value=later),
            pytest.raises(optout.InvalidToken),
        ):
            optout.read_token(token)

    def test_a_token_from_another_store_is_refused(
        self, types, bind_tenant_and_schema
    ):
        token = optout.make_token(ADDRESS, MARKETING)
        bind_tenant_and_schema(SimpleNamespace(schema_name="beta"))

        with pytest.raises(optout.InvalidToken, match="another store"):
            optout.read_token(token)

        assert not EmailOptOut.objects.exists()

    def test_a_token_for_a_type_that_takes_no_opt_out_is_refused(self, types):
        with pytest.raises(optout.InvalidToken, match="no opt-out"):
            optout.read_token(optout.make_token(ADDRESS, TRANSACTIONAL))

    def test_a_token_for_a_type_that_left_the_catalogue_is_refused(self, types):
        with pytest.raises(optout.InvalidToken):
            optout.read_token(optout.make_token(ADDRESS, "no.such"))
