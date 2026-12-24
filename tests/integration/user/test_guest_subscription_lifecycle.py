"""What happens to a guest newsletter row after the form: it follows its
address to an account once that account proves it owns the address,
it is part of that person's GDPR export and erasure, and it is purged
if never confirmed."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed
from django.utils import timezone

from tests.utils.provider_signup import provider_signup
from tests.utils.signed_out import signed_out_request
from user.factories.account import UserAccountFactory
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.services.gdpr import anonymise_and_delete_user, compile_user_data
from user.services.subscription import (
    subscribe_email_to_newsletter,
)
from user.services.subscription_claim import claim_guest_subscriptions
from user.tasks import (
    purge_unconfirmed_guest_subscriptions,
    send_subscription_confirmation_email_task,
)

pytestmark = pytest.mark.django_db

Status = UserSubscription.SubscriptionStatus


@pytest.fixture
def topic():
    return SubscriptionTopic.objects.create(
        slug="newsletter",
        name="Newsletter",
        category=SubscriptionTopic.TopicCategory.NEWSLETTER,
        is_default=True,
    )


def _guest(topic, email="guest@example.com", **kwargs):
    return UserSubscription.objects.create(
        topic=topic,
        email=email,
        source=UserSubscription.Source.NEWSLETTER_FORM,
        consent_text="I agree.",
        consent_ip="203.0.113.9",
        **kwargs,
    )


def _address(user, email, *, verified):
    EmailAddress.objects.filter(user=user).delete()
    return EmailAddress.objects.create(
        user=user, email=email, verified=verified, primary=True
    )


class TestClaim:
    def test_email_confirmed_claims_guest_rows(self, topic):
        guest = _guest(topic, status=Status.ACTIVE)
        user = UserAccountFactory(email="guest@example.com")
        address = _address(user, "Guest@Example.com", verified=True)

        email_confirmed.send(
            sender=EmailAddress,
            request=signed_out_request(),
            email_address=address,
        )

        guest.refresh_from_db()
        assert guest.user == user
        # The consent record travels with the row.
        assert guest.consent_text == "I agree."

    def test_unverified_address_claims_nothing(self, topic):
        guest = _guest(topic)
        user = UserAccountFactory(email="guest@example.com")
        address = _address(user, "guest@example.com", verified=False)

        email_confirmed.send(
            sender=EmailAddress,
            request=signed_out_request(),
            email_address=address,
        )

        guest.refresh_from_db()
        assert guest.user is None

    def test_signup_with_a_verified_address_claims(self, topic):
        """A social signup arrives with the address already verified, and
        no email_confirmed follows."""
        guest = _guest(topic)

        user = provider_signup("guest@example.com")

        guest.refresh_from_db()
        assert guest.user == user

    def test_an_address_differing_in_a_non_ascii_letter_claims_nothing(
        self, topic
    ):
        """A letter before the ``@`` folds only when it is ASCII."""
        guest = _guest(topic, status=Status.ACTIVE)
        user = UserAccountFactory(email=f"gue{chr(0x17F)}t@example.com")
        address = _address(user, user.email, verified=True)

        email_confirmed.send(
            sender=EmailAddress,
            request=signed_out_request(),
            email_address=address,
        )

        assert claim_guest_subscriptions(user, user.email) == 0
        guest.refresh_from_db()
        assert guest.user is None

    def test_a_form_submission_is_filed_under_its_own_mailbox_only(self, topic):
        user = UserAccountFactory(email=f"gue{chr(0x17F)}t@example.com")
        _address(user, user.email, verified=True)

        result = subscribe_email_to_newsletter(
            topic=topic,
            email="guest@example.com",
            consent_text="I agree.",
            consent_ip=None,
            consent_user_agent="",
            language="en",
            consented_at=timezone.now(),
        )

        assert result is not None
        assert result.subscription.user_id is None
        assert result.subscription.email == "guest@example.com"

    def test_conflict_a_later_consent_beats_an_unsubscribe(self, topic):
        user = UserAccountFactory(email="guest@example.com")
        own = UserSubscription.objects.create(
            user=user,
            topic=topic,
            status=Status.UNSUBSCRIBED,
            unsubscribed_at=timezone.now() - timedelta(days=2),
        )
        guest = _guest(
            topic,
            status=Status.ACTIVE,
            confirmed_at=timezone.now() - timedelta(days=1),
        )

        assert claim_guest_subscriptions(user, "guest@example.com") == 1

        assert not UserSubscription.objects.filter(pk=own.pk).exists()
        guest.refresh_from_db()
        assert guest.user == user

    @pytest.mark.parametrize("unsubscribed", ["account", "guest"])
    def test_conflict_an_older_consent_does_not_undo_an_unsubscribe(
        self, topic, unsubscribed
    ):
        consented = {
            "status": Status.ACTIVE,
            "confirmed_at": timezone.now() - timedelta(days=2),
        }
        ended = {
            "status": Status.UNSUBSCRIBED,
            "unsubscribed_at": timezone.now() - timedelta(days=1),
        }
        user = UserAccountFactory(email="guest@example.com")
        own = UserSubscription.objects.create(
            user=user,
            topic=topic,
            **(ended if unsubscribed == "account" else consented),
        )
        guest = _guest(
            topic, **(ended if unsubscribed == "guest" else consented)
        )

        claim_guest_subscriptions(user, "guest@example.com")

        [row] = UserSubscription.objects.filter(topic=topic)
        assert (row.user, row.status) == (user, Status.UNSUBSCRIBED)
        assert row.pk == (own if unsubscribed == "account" else guest).pk

    def test_conflict_an_unconfirmed_row_does_not_undo_an_unsubscribe(
        self, topic
    ):
        topic.requires_confirmation = True
        topic.save(update_fields=["requires_confirmation"])
        user = UserAccountFactory(email="guest@example.com")
        own = UserSubscription.objects.create(
            user=user,
            topic=topic,
            status=Status.UNSUBSCRIBED,
            unsubscribed_at=timezone.now() - timedelta(days=2),
        )
        _guest(topic, status=Status.ACTIVE)

        claim_guest_subscriptions(user, "guest@example.com")

        [row] = UserSubscription.objects.filter(topic=topic)
        assert (row.pk, row.status) == (own.pk, Status.UNSUBSCRIBED)

    def test_conflict_active_account_row_wins(self, topic):
        guest = _guest(topic, status=Status.PENDING)
        user = UserAccountFactory(email="guest@example.com")
        own = UserSubscription.objects.create(
            user=user, topic=topic, status=Status.ACTIVE
        )

        assert claim_guest_subscriptions(user, "guest@example.com") == 0

        assert not UserSubscription.objects.filter(pk=guest.pk).exists()
        own.refresh_from_db()
        assert own.status == Status.ACTIVE

    def test_conflict_neither_active_keeps_the_account_row(self, topic):
        guest = _guest(topic, status=Status.PENDING)
        user = UserAccountFactory(email="guest@example.com")
        own = UserSubscription.objects.create(
            user=user, topic=topic, status=Status.UNSUBSCRIBED
        )

        claim_guest_subscriptions(user, "guest@example.com")

        assert not UserSubscription.objects.filter(pk=guest.pk).exists()
        assert UserSubscription.objects.filter(pk=own.pk).exists()


class TestGdpr:
    def test_export_includes_guest_rows_of_verified_addresses(self, topic):
        user = UserAccountFactory(email="owner@example.com")
        _address(user, "owner@example.com", verified=True)
        guest = _guest(topic, email="OWNER@example.com")
        stranger = _guest(topic, email="stranger@example.com")

        exported = compile_user_data(user)["subscriptions"]

        ids = {row["id"] for row in exported}
        assert guest.id in ids
        assert stranger.id not in ids
        entry = next(row for row in exported if row["id"] == guest.id)
        assert entry["consent_text"] == "I agree."
        assert entry["consent_ip"] == "203.0.113.9"

    def test_export_skips_guest_rows_of_unverified_addresses(self, topic):
        """An unverified address may be someone else's — their consent
        record (IP, user agent) is not this account's to download."""
        user = UserAccountFactory(email="owner@example.com")
        _address(user, "owner@example.com", verified=False)
        guest = _guest(topic, email="owner@example.com")

        ids = {row["id"] for row in compile_user_data(user)["subscriptions"]}
        assert guest.id not in ids

    def test_erasure_deletes_guest_rows_of_verified_addresses(self, topic):
        user = UserAccountFactory(email="owner@example.com")
        _address(user, "owner@example.com", verified=True)
        guest = _guest(topic, email="owner@example.com")
        stranger = _guest(topic, email="stranger@example.com")

        counts = anonymise_and_delete_user(user)

        assert counts["guest_subscriptions"] == 1
        assert not UserSubscription.objects.filter(pk=guest.pk).exists()
        assert UserSubscription.objects.filter(pk=stranger.pk).exists()


class TestPurge:
    def test_purges_only_stale_unconfirmed_guest_rows(self, topic):
        old = timezone.now() - timedelta(days=31)
        stale = _guest(topic, email="stale@example.com", status=Status.PENDING)
        fresh = _guest(topic, email="fresh@example.com", status=Status.PENDING)
        confirmed = _guest(
            topic, email="confirmed@example.com", status=Status.ACTIVE
        )
        account_row = UserSubscription.objects.create(
            user=UserAccountFactory(), topic=topic, status=Status.PENDING
        )
        UserSubscription.objects.filter(
            pk__in=[stale.pk, confirmed.pk, account_row.pk]
        ).update(confirmation_sent_at=old)
        UserSubscription.objects.filter(pk=fresh.pk).update(
            confirmation_sent_at=timezone.now() - timedelta(days=29)
        )

        result = purge_unconfirmed_guest_subscriptions.apply().result

        assert result == {"status": "success", "deleted": 1}
        assert not UserSubscription.objects.filter(pk=stale.pk).exists()
        assert (
            UserSubscription.objects.filter(
                pk__in=[fresh.pk, confirmed.pk, account_row.pk]
            ).count()
            == 3
        )


class TestConfirmationRetry:
    def test_a_failed_send_is_retried_three_times_five_minutes_apart(
        self, topic
    ):
        row = UserSubscription(topic=topic, email="retry@example.com")
        row.arm_confirmation()
        row.save()

        assert send_subscription_confirmation_email_task.max_retries == 3
        assert (
            send_subscription_confirmation_email_task.default_retry_delay == 300
        )
        with (
            patch(
                "user.services.subscription_mail.send_subscription_confirmation",
                side_effect=OSError("smtp down"),
            ),
            patch.object(
                send_subscription_confirmation_email_task,
                "retry",
                side_effect=RuntimeError("retry scheduled"),
            ) as retry,
        ):
            with pytest.raises(RuntimeError, match="retry scheduled"):
                send_subscription_confirmation_email_task.run(row.id)
        retry.assert_called_once()
