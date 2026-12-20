"""One mailbox, compared one way: ASCII letters fold, nothing else does.

``fold_mailbox`` / ``is_same_mailbox`` in Python and the ``same_mailbox``
lookup in SQL. A non-ASCII letter that a linguistic case mapping turns
into an ASCII one (U+0131 dotless i, U+017F long s) keeps the address a
different mailbox.
"""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress

from core.utils.email import fold_mailbox, is_same_mailbox
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

DOTLESS_I = chr(0x131)
LONG_S = chr(0x17F)

LOOKALIKES = [
    pytest.param("buyer@gmail.com", f"buyer@gma{DOTLESS_I}l.com", id="i"),
    pytest.param("buyer@shop.com", f"buyer@{LONG_S}hop.com", id="s"),
    pytest.param("seller@shop.com", f"{LONG_S}eller@shop.com", id="local"),
]


class TestFoldMailbox:
    def test_ascii_letters_fold(self):
        assert fold_mailbox("Buyer@Example.COM") == "buyer@example.com"

    @pytest.mark.parametrize(("stored", "typed"), LOOKALIKES)
    def test_other_letters_stay(self, stored, typed):
        assert fold_mailbox(typed) != fold_mailbox(stored)

    def test_non_ascii_letters_are_kept_as_written(self):
        assert fold_mailbox("ÉLENA@Éxample.com") == "Élena@Éxample.com"


class TestIsSameMailbox:
    def test_case_and_space_aside(self):
        assert is_same_mailbox("  Buyer@Example.COM ", "buyer@example.com")

    @pytest.mark.parametrize(("stored", "typed"), LOOKALIKES)
    def test_a_lookalike_is_another_mailbox(self, stored, typed):
        assert not is_same_mailbox(typed, stored)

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

    @pytest.mark.parametrize(("stored", "typed"), LOOKALIKES)
    def test_a_lookalike_matches_nothing(self, stored, typed):
        UserAccountFactory(email=stored)
        # The database's own case mapping folds the two together, which
        # is why the lookup exists.
        assert UserAccount.objects.filter(email__iexact=typed).exists()

        assert not UserAccount.objects.filter(
            email__same_mailbox=typed
        ).exists()

    @pytest.mark.parametrize(("stored", "typed"), LOOKALIKES)
    def test_a_stored_lookalike_is_not_matched_either(self, stored, typed):
        UserAccountFactory(email=typed)

        assert not UserAccount.objects.filter(
            email__same_mailbox=stored
        ).exists()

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
