"""One mailbox, compared one way: ASCII letters fold, and so does the case
of a domain's letters; nothing else does.

``fold_mailbox`` / ``is_same_mailbox`` in Python and the ``same_mailbox``
lookup in SQL. An address that differs from another in any non-ASCII letter
before the ``@`` is another mailbox, whatever that letter's case mappings
are.
"""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress

from core.utils.email import (
    fold_mailbox,
    is_same_mailbox,
    normalise_address,
)
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

# Pairs of addresses that differ in one non-ASCII letter whose case
# mappings (SQL UPPER/LOWER under a linguistic collation, str.lower,
# str.casefold) produce an ASCII letter.
OTHER_LETTERS = [
    pytest.param("ki@example.test", f"{chr(0x212A)}i@example.test", id="212A"),
    pytest.param("in@example.test", f"{chr(0x130)}n@example.test", id="0130"),
    pytest.param("ti@example.test", f"t{chr(0x131)}@example.test", id="0131"),
    pytest.param("si@example.test", f"{chr(0x17F)}i@example.test", id="017F"),
]
# What str.casefold alone also folds.
CASEFOLD_ONLY = [
    pytest.param("ss@example.test", f"{chr(0xDF)}@example.test", id="00DF"),
    pytest.param("ff@example.test", f"{chr(0xFB00)}@example.test", id="FB00"),
]


class TestFoldMailbox:
    def test_ascii_letters_fold(self):
        assert fold_mailbox("Buyer@Example.COM") == "buyer@example.com"

    @pytest.mark.parametrize(("plain", "other"), OTHER_LETTERS + CASEFOLD_ONLY)
    def test_other_letters_are_kept_as_written(self, plain, other):
        assert fold_mailbox(other) == other
        assert fold_mailbox(other) != fold_mailbox(plain)

    def test_a_non_ascii_capital_folds_in_the_domain_only(self):
        assert fold_mailbox("ÉLENA@Éxample.test") == "Élena@éxample.test"


class TestNormaliseAddress:
    def test_only_the_domain_changes(self):
        assert (
            normalise_address("Éva.Buyer@ShOp.Éxample.ΕΛ")
            == "Éva.Buyer@shop.éxample.ελ"
        )

    def test_an_ascii_address_is_kept_as_written(self):
        assert normalise_address("Buyer@Example.COM") == "Buyer@Example.COM"

    def test_a_final_sigma_is_the_one_allauth_stores(self):
        assert normalise_address("name@ΝΕΟΣ-ΚΟΣΜΟΣ.gr") == (
            "name@ΝΕΟΣ-ΚΟΣΜΟΣ.gr".lower()
        )

    def test_an_ascii_local_part_folds_as_str_lower_did(self):
        """The keys stored before were made with ``str.lower``: with an ASCII
        local part the mailbox is that same string, whatever the domain
        holds. Every code point of the two planes that carry case rules,
        where its neighbours can change them."""
        templates = (
            "Name@{}.GR",
            "Name@ΟΔΟΣ{}.GR",
            "Name@ΟΔΟΣ{}ΑΛΦΑ.GR",
            "Name@{}Σ.GR",
        )
        differ = [
            address
            for code in range(0x20000)
            if not 0xD800 <= code <= 0xDFFF and code != ord("@")
            for template in templates
            if fold_mailbox(address := template.format(chr(code)))
            != address.lower()
        ]

        assert differ == []


class TestIsSameMailbox:
    def test_case_and_space_aside(self):
        assert is_same_mailbox("  Buyer@Example.COM ", "buyer@example.com")

    @pytest.mark.parametrize(("plain", "other"), OTHER_LETTERS + CASEFOLD_ONLY)
    def test_another_letter_is_another_mailbox(self, plain, other):
        assert not is_same_mailbox(other, plain)
        assert not is_same_mailbox(plain, other)

    def test_a_domain_in_other_non_ascii_case_is_the_same(self):
        assert is_same_mailbox("buyer@Éxample.test", "buyer@éxample.test")

    @pytest.mark.parametrize("given", [None, "", "   ", 7])
    def test_no_value_is_no_mailbox(self, given):
        assert not is_same_mailbox(given, "buyer@example.com")


@pytest.mark.django_db
class TestSameMailboxLookup:
    def test_matches_across_ascii_case(self):
        user = UserAccountFactory(email="buyer@example.com")

        found = UserAccount.objects.filter(
            email__same_mailbox="Buyer@Example.COM"
        )

        assert list(found) == [user]

    @pytest.mark.parametrize(("plain", "other"), OTHER_LETTERS + CASEFOLD_ONLY)
    def test_another_letter_matches_nothing(self, plain, other):
        UserAccountFactory(email=plain)

        assert not UserAccount.objects.filter(
            email__same_mailbox=other
        ).exists()

    @pytest.mark.parametrize(("plain", "other"), OTHER_LETTERS + CASEFOLD_ONLY)
    def test_a_stored_other_letter_is_not_matched_either(self, plain, other):
        UserAccountFactory(email=other)

        assert not UserAccount.objects.filter(
            email__same_mailbox=plain
        ).exists()

    def test_matches_a_domain_given_in_other_non_ascii_case(self):
        user = UserAccountFactory(email="buyer@éxample.test")

        found = UserAccount.objects.filter(
            email__same_mailbox="Buyer@Éxample.TEST"
        )

        assert list(found) == [user]

    def test_compares_across_a_relation(self):
        user = UserAccountFactory(email="buyer@example.com")
        EmailAddress.objects.filter(user=user).delete()
        EmailAddress.objects.create(
            user=user, email="buyer@example.com", verified=True, primary=True
        )

        found = UserAccount.objects.filter(
            emailaddress__email__same_mailbox="BUYER@example.com"
        )

        assert list(found) == [user]
