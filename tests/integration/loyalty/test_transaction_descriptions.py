"""A shopper reads what their points are for in their own language.

The rows hold English whatever language they were written in, and rows from
before the reader was translated hold the same sentences.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from loyalty import descriptions
from loyalty.enum import TransactionType
from loyalty.models import PointsTransaction
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(db):
    switch_store_settings(LOYALTY_ENABLED=True)
    return UserAccountFactory(num_addresses=0)


def _read(user, description: str, language: str, **values) -> str:
    row = PointsTransaction.objects.create(
        user=user,
        points=1,
        transaction_type=TransactionType.ADJUST,
        description=description,
        **values,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    results = client.get(
        reverse("loyalty:loyalty-transactions"),
        headers={"X-Language": language, "Accept-Language": language},
    ).json()["results"]
    [found] = [entry for entry in results if entry["id"] == row.pk]
    return found["description"]


STORED = [
    (
        "Points earned for Καφές x2 μερίδες 50% x3",
        "Πόντοι για Καφές x2 μερίδες 50% x3",
    ),
    (
        "Points reversed for order #12",
        "Ανάκληση των πόντων της παραγγελίας #12",
    ),
    (
        "Redeemed 100 points for 1.00 EUR discount",
        "Εξαργύρωση 100 πόντων για έκπτωση 1.00 EUR",
    ),
    (
        "Redeemed points restored for order #12",
        "Επιστροφή των πόντων που εξαργυρώθηκαν στην παραγγελία #12",
    ),
    (
        "Points expired from transaction 7",
        "Λήξη των πόντων της συναλλαγής 7",
    ),
    ("New customer bonus", "Μπόνους νέου πελάτη"),
    (
        "New customer bonus reversed for order #12",
        "Ανάκληση του μπόνους νέου πελάτη για την παραγγελία #12",
    ),
    ("Daily reading reward", "Ανταμοιβή καθημερινής ανάγνωσης"),
    ("Quiz reward", "Πόντοι για κουίζ"),
    ("Referral reward", "Επιβράβευση σύστασης"),
    ("Referral reward taken back", "Ανάκληση της επιβράβευσης σύστασης"),
    (
        "Referral welcome reward",
        "Επιβράβευση πρώτης παραγγελίας μετά από σύσταση",
    ),
    (
        "Referral welcome reward taken back",
        "Ανάκληση της επιβράβευσης πρώτης παραγγελίας μετά από σύσταση",
    ),
]


@pytest.mark.parametrize(("stored", "greek"), STORED)
def test_a_stored_sentence_is_read_in_the_requests_language(
    user, stored, greek
):
    assert _read(user, stored, "el") == greek
    assert _read(user, stored, "en") == stored


def test_every_sentence_is_covered_above():
    matched = {
        sentence
        for stored, _greek in STORED
        for pattern, sentence in descriptions._PATTERNS
        if pattern.fullmatch(stored)
    }

    assert matched == set(descriptions._SENTENCES)


@pytest.mark.parametrize("reason", ["", "Sorry for the delay", "100% yours"])
def test_any_other_text_is_shown_as_it_is(user, reason):
    assert _read(user, reason, "el") == reason


def test_a_reason_staff_typed_is_never_translated(user):
    assert (
        _read(user, "New customer bonus", "el", created_by_id=user.pk)
        == "New customer bonus"
    )
