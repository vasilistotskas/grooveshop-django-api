"""One guest newsletter row per mailbox, and an account's guest rows are
its own however a non-ASCII domain was typed."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.db import IntegrityError, connection, transaction
from django.db.models.query import QuerySet
from django.utils import timezone

from user.factories.account import UserAccountFactory
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.services import subscription as subscription_service
from user.services.gdpr import compile_user_data
from user.services.subscription import subscribe_email_to_newsletter

pytestmark = pytest.mark.django_db

#: Under the database collation; dropped by the next release.
OLD_INDEX = "user_sub_unique_guest_email_topic"
NEW_INDEX = "user_sub_unique_guest_mailbox_topic"


@pytest.fixture
def topic():
    return SubscriptionTopic.objects.create(
        slug="newsletter",
        name="Newsletter",
        category=SubscriptionTopic.TopicCategory.NEWSLETTER,
        is_default=True,
    )


def _submit(topic, email):
    return subscribe_email_to_newsletter(
        topic=topic,
        email=email,
        consent_text="I agree.",
        consent_ip=None,
        consent_user_agent="",
        language="el",
        consented_at=timezone.now(),
    )


def _guest(topic, email):
    return UserSubscription.objects.create(topic=topic, email=email)


def test_one_domain_in_two_cases_is_one_row(topic):
    _submit(topic, "name@Éxample.gr")

    # Inside the resend cooldown: the row is found, so nothing more is sent.
    assert _submit(topic, "name@éxample.gr") is None
    assert [row.email for row in UserSubscription.objects.all()] == [
        "name@éxample.gr"
    ]


@pytest.mark.parametrize("typed", ["name@Éxample.gr", "name@ΝΕΟΣ-ΚΟΣΜΟΣ.gr"])
def test_an_account_exports_the_row_typed_with_capitals(topic, typed):
    # allauth stores an account's address as ``str.lower`` writes it.
    user = UserAccountFactory(email=typed.lower())
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(
        user=user, email=typed.lower(), verified=True, primary=True
    )
    guest = _guest(topic, typed)

    exported = compile_user_data(user)["subscriptions"]

    assert [row["id"] for row in exported] == [guest.pk]


def test_the_new_index_holds_one_row_per_mailbox_by_itself(topic):
    with connection.cursor() as cursor:
        cursor.execute(f'DROP INDEX "{OLD_INDEX}"')
    _guest(topic, "name@example.com")

    with pytest.raises(IntegrityError, match=NEW_INDEX), transaction.atomic():
        _guest(topic, "Name@Example.COM")

    # Another letter before the ``@`` is another mailbox.
    _guest(topic, f"nam{chr(0x130)}@example.com")
    assert UserSubscription.objects.count() == 2


def test_a_row_the_old_index_holds_the_place_of_is_reported(topic):
    """A row stored before addresses were written in one form."""
    row = _guest(topic, "name@example.gr")
    UserSubscription.objects.filter(pk=row.pk).update(email="name@Éxample.gr")

    with patch.object(subscription_service.logger, "error") as error:
        result = _submit(topic, "name@éxample.gr")

    assert result is None
    error.assert_called_once()
    assert "name@" not in str(error.call_args)
    assert UserSubscription.objects.get().email == "name@Éxample.gr"


def test_a_concurrent_signup_is_not_reported(topic):
    _guest(topic, "name@example.gr")

    with (
        # The read that finds nothing, as before the other insert committed.
        patch.object(QuerySet, "first", lambda self: None),
        patch.object(subscription_service.logger, "error") as error,
    ):
        result = _submit(topic, "name@example.gr")

    assert result is None
    error.assert_not_called()
    assert UserSubscription.objects.count() == 1
