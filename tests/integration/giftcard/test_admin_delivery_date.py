"""The admin refuses a delivery date the card would not live to see
(``GiftCardService.validate_delivery_date``)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory

from giftcard.admin import GiftCardAdmin
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCard
from tests.utils.staff import stamp_platform_identity
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("money_store"),
]

NOW = datetime(2026, 12, 25, 10, tzinfo=UTC)


def _refused(latest: str) -> list[str]:
    message = (
        "The gift card would expire before it is delivered. "
        f"Choose a delivery date up to {latest}."
    )
    return [message]


def _errors(card: GiftCard | None = None, **dates: str) -> list[str]:
    """The delivery date's errors when staff save the form with *dates*
    (Athens time), for a new card or for *card*."""
    request = RequestFactory().post("/admin/giftcard/giftcard/")
    request.user = stamp_platform_identity(
        UserAccountFactory(is_staff=True, is_superuser=True)
    )
    admin = GiftCardAdmin(GiftCard, AdminSite())
    data = {"initial_value_0": "50", "initial_value_1": "EUR"}
    for name, moment in dates.items():
        data[f"{name}_0"], data[f"{name}_1"] = moment.split(" ")
    form = admin.get_form(request, card, change=card is not None)(
        data=data, instance=card
    )
    with patch("giftcard.services.timezone.now", return_value=NOW):
        return list(form.errors.get("deliver_at", []))


def test_a_new_card_without_an_expiry_has_the_default_one():
    assert _errors(deliver_at="2031-12-23 12:00:00") == []
    assert _errors(deliver_at="2031-12-23 12:00:01") == _refused(
        "12/23/2031 noon"
    )


def test_a_new_card_is_held_to_the_expiry_staff_gave_it():
    expires = "2027-01-31 12:00:00"

    assert _errors(deliver_at="2027-01-30 12:00:00", expires_at=expires) == []
    assert _errors(
        deliver_at="2027-01-31 09:00:00", expires_at=expires
    ) == _refused("01/30/2027 noon")


def test_a_card_that_never_expires_takes_any_date():
    card = GiftCardFactory(expires_at=None)

    assert _errors(card, deliver_at="2099-01-01 09:00:00") == []


def test_an_expiry_moved_before_the_delivery_is_refused():
    card = GiftCardFactory(
        deliver_at=datetime(2027, 3, 1, 7, tzinfo=UTC),
        expires_at=datetime(2031, 1, 1, 10, tzinfo=UTC),
    )

    assert _errors(
        card,
        deliver_at="2027-03-01 09:00:00",
        expires_at="2027-02-01 12:00:00",
    ) == _refused("01/31/2027 noon")


@pytest.mark.parametrize(
    ("delivered_at", "expires_at"),
    [(None, "2027-02-01 12:00:00"), (NOW, "2027-01-15 12:00:00")],
    ids=["neither date moved", "already delivered"],
)
def test_a_save_the_dates_do_not_matter_to_is_not_refused(
    delivered_at, expires_at
):
    card = GiftCardFactory(
        deliver_at=datetime(2027, 3, 1, 7, tzinfo=UTC),
        expires_at=datetime(2027, 2, 1, 10, tzinfo=UTC),
        delivered_at=delivered_at,
    )

    assert (
        _errors(card, deliver_at="2027-03-01 09:00:00", expires_at=expires_at)
        == []
    )
