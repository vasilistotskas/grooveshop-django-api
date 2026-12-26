"""Objecting to being chosen for a newsletter campaign by one's purchases.

Covers the three surfaces:
- the customer's page (``UserAdmin``),
- the newsletter subscriber's page (``UserSubscriptionAdmin``), for both guest
  and account subscriptions, and
- the customer's own preferences (``GET`` / ``PATCH /api/v1/user/email-preferences``).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.test import RequestFactory
from django.urls import reverse
from django.utils import translation
from rest_framework import status
from rest_framework.test import APIClient

from admin.displays import format_dt
from emails import optout
from emails.gates import FeatureGate
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    NEWSLETTER_BY_PURCHASES,
    EmailOptOut,
    EmailSwitch,
)
from emails.registry import registry
from tests.utils.emails import open_email_gates  # noqa: F401
from user.admin.subscription import UserSubscriptionAdmin
from user.admin.user import UserAdmin
from user.factories.account import UserAccountFactory
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
from user.models import UserAccount, UserSubscription
from user.services.purchase_selection import object_to_choosing_by_purchases
from user.services.subscription import (
    opt_out_of_marketing,
    refuse_marketing_without_consent,
    set_marketing_preferences,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("open_email_gates"),
]


def _admin_request(user=None):
    request = RequestFactory().post("/", data={"_form_submitted": "on"})
    request.user = user or UserAccountFactory(
        is_staff=True, is_superuser=True, num_addresses=0
    )
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _user_admin() -> UserAdmin:
    return UserAdmin(UserAccount, admin.site)


def _sub_admin() -> UserSubscriptionAdmin:
    return UserSubscriptionAdmin(UserSubscription, admin.site)


def _pref_url() -> str:
    return reverse("user-email-preferences")


def _pref_state(response) -> dict[str, bool]:
    return {row["key"]: row["enabled"] for row in response.data["types"]}


@pytest.mark.assert_english
def test_customer_admin_records_objection_without_ending_newsletter():
    customer = UserAccountFactory(num_addresses=0)
    topic = SubscriptionTopicFactory(
        category=SubscriptionTopicFactory._meta.model.TopicCategory.NEWSLETTER
    )
    sub = UserSubscriptionFactory(
        user=customer,
        topic=topic,
        status=UserSubscription.SubscriptionStatus.ACTIVE,
    )
    page = _user_admin()
    request = _admin_request()

    assert page.has_object_to_purchase_selection_permission(
        request, str(customer.pk)
    )
    assert not page.has_object_to_purchase_selection_permission(request, None)

    response = page.object_to_purchase_selection(
        request, object_id=str(customer.pk)
    )

    assert response["HX-Redirect"] == reverse(
        "admin:user_useraccount_change", args=[customer.pk]
    )
    row = EmailOptOut.objects.get()
    assert row.address_hash == optout.address_hash(customer.email)
    assert row.type_key == NEWSLETTER_BY_PURCHASES
    assert row.source == EmailOptOut.Source.STAFF

    customer.refresh_from_db()
    sub.refresh_from_db()
    assert customer.marketing_opted_out_at is None
    assert sub.status == UserSubscription.SubscriptionStatus.ACTIVE
    assert sub.unsubscribed_at is None
    assert not page.has_object_to_purchase_selection_permission(
        request, str(customer.pk)
    )
    assert not optout.is_opted_out(
        customer.email, registry.get("order.review_request")
    )

    assert page.refused_marketing(customer) == (
        "Choosing newsletters by purchases · Store staff · "
        f"{format_dt(row.created_at)}"
    )
    with translation.override("el"):
        assert page.refused_marketing(customer) == (
            "Επιλογή newsletter με βάση τις αγορές · "
            f"Προσωπικό καταστήματος · {format_dt(row.created_at)}"
        )


@pytest.mark.assert_english
def test_subscriber_admin_records_objection_for_guest_without_ending_newsletter():
    topic = SubscriptionTopicFactory(
        category=SubscriptionTopicFactory._meta.model.TopicCategory.NEWSLETTER
    )
    sub = UserSubscriptionFactory(
        user=None,
        email="guest@example.test",
        topic=topic,
        status=UserSubscription.SubscriptionStatus.ACTIVE,
    )
    page = _sub_admin()
    request = _admin_request()

    assert str(page.refused_marketing(sub)) == "Nothing"
    assert page.has_object_to_purchase_selection_permission(
        request, str(sub.pk)
    )

    response = page.object_to_purchase_selection(request, object_id=str(sub.pk))

    assert response["HX-Redirect"] == reverse(
        "admin:user_usersubscription_change", args=[sub.pk]
    )
    row = EmailOptOut.objects.get()
    assert row.address_hash == optout.address_hash("guest@example.test")
    assert row.type_key == NEWSLETTER_BY_PURCHASES
    assert row.source == EmailOptOut.Source.STAFF

    sub.refresh_from_db()
    assert sub.status == UserSubscription.SubscriptionStatus.ACTIVE
    assert sub.unsubscribed_at is None
    assert not page.has_object_to_purchase_selection_permission(
        request, str(sub.pk)
    )
    assert page.refused_marketing(sub) == (
        "Choosing newsletters by purchases · Store staff · "
        f"{format_dt(row.created_at)}"
    )


def test_subscriber_admin_records_objection_for_account_subscription():
    customer = UserAccountFactory(email="member@example.test", num_addresses=0)
    topic = SubscriptionTopicFactory(
        category=SubscriptionTopicFactory._meta.model.TopicCategory.NEWSLETTER
    )
    sub = UserSubscriptionFactory(
        user=customer,
        email="",
        topic=topic,
        status=UserSubscription.SubscriptionStatus.ACTIVE,
    )
    page = _sub_admin()
    request = _admin_request()

    response = page.object_to_purchase_selection(request, object_id=str(sub.pk))

    assert response["HX-Redirect"] == reverse(
        "admin:user_usersubscription_change", args=[sub.pk]
    )
    row = EmailOptOut.objects.get()
    assert row.address_hash == optout.address_hash("member@example.test")
    assert row.type_key == NEWSLETTER_BY_PURCHASES
    assert row.source == EmailOptOut.Source.STAFF
    customer.refresh_from_db()
    assert customer.marketing_opted_out_at is None
    sub.refresh_from_db()
    assert sub.status == UserSubscription.SubscriptionStatus.ACTIVE


def test_repeating_the_objection_keeps_the_original_record():
    customer = UserAccountFactory(num_addresses=0)

    first = object_to_choosing_by_purchases(
        customer.email, account_pk=customer.pk, source=EmailOptOut.Source.STAFF
    )
    row = EmailOptOut.objects.get()

    second = object_to_choosing_by_purchases(
        customer.email,
        account_pk=customer.pk,
        source=EmailOptOut.Source.ACCOUNT,
    )

    assert first is True
    assert second is False
    after = EmailOptOut.objects.get()
    assert after.pk == row.pk
    assert after.created_at == row.created_at
    assert after.source == EmailOptOut.Source.STAFF


def test_account_objection_uses_current_locked_address():
    customer = UserAccountFactory(email="old@example.test", num_addresses=0)
    UserAccount.objects.filter(pk=customer.pk).update(email="now@example.test")

    recorded = object_to_choosing_by_purchases(
        "old@example.test",
        account_pk=customer.pk,
        source=EmailOptOut.Source.STAFF,
    )

    assert recorded is True
    row = EmailOptOut.objects.get()
    assert row.address_hash == optout.address_hash("now@example.test")


def test_customer_can_object_and_lift_in_email_preferences():
    customer = UserAccountFactory(num_addresses=0)
    client = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    client.force_authenticate(customer)

    initial = client.get(_pref_url())
    assert initial.status_code == status.HTTP_200_OK
    assert _pref_state(initial)[NEWSLETTER_BY_PURCHASES] is True

    declined = client.patch(
        _pref_url(),
        {"types": [{"key": NEWSLETTER_BY_PURCHASES, "enabled": False}]},
        format="json",
    )
    assert declined.status_code == status.HTTP_200_OK
    state = _pref_state(declined)
    assert state[NEWSLETTER_BY_PURCHASES] is False
    assert all(
        enabled
        for key, enabled in state.items()
        if key != NEWSLETTER_BY_PURCHASES
    )
    row = EmailOptOut.objects.get()
    assert row.type_key == NEWSLETTER_BY_PURCHASES
    assert row.source == EmailOptOut.Source.ACCOUNT

    lifted = client.patch(
        _pref_url(),
        {"types": [{"key": NEWSLETTER_BY_PURCHASES, "enabled": True}]},
        format="json",
    )
    assert lifted.status_code == status.HTTP_200_OK
    assert _pref_state(lifted)[NEWSLETTER_BY_PURCHASES] is True
    assert not EmailOptOut.objects.exists()


@pytest.mark.assert_english
def test_lifting_and_re_objecting_under_marketing_without_consent():
    customer = UserAccountFactory(num_addresses=0)
    refuse_marketing_without_consent(
        customer, source=EmailOptOut.Source.CHECKOUT
    )
    page = _user_admin()
    request = _admin_request()
    assert not page.has_object_to_purchase_selection_permission(
        request, str(customer.pk)
    )

    set_marketing_preferences(
        customer.pk, choices={NEWSLETTER_BY_PURCHASES: True}
    )
    assert not optout.is_choosing_by_purchases_refused(customer.email)
    assert page.has_object_to_purchase_selection_permission(
        request, str(customer.pk)
    )
    assert "Choosing newsletters by purchases" in str(
        page.refused_marketing(customer)
    )

    recorded = object_to_choosing_by_purchases(
        customer.email, account_pk=customer.pk, source=EmailOptOut.Source.STAFF
    )
    assert recorded is True
    assert optout.is_choosing_by_purchases_refused(customer.email)
    without_consent = EmailOptOut.objects.get(
        type_key=MARKETING_WITHOUT_CONSENT
    )
    assert without_consent.except_types == []
    by_purchases = EmailOptOut.objects.get(type_key=NEWSLETTER_BY_PURCHASES)
    assert by_purchases.source == EmailOptOut.Source.STAFF


def test_preference_is_hidden_when_newsletter_is_unavailable():
    customer = UserAccountFactory(num_addresses=0)
    client = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    client.force_authenticate(customer)

    with patch.object(FeatureGate, "is_open", return_value=False):
        assert NEWSLETTER_BY_PURCHASES not in _pref_state(
            client.get(_pref_url())
        )
        refused = client.patch(
            _pref_url(),
            {"types": [{"key": NEWSLETTER_BY_PURCHASES, "enabled": False}]},
            format="json",
        )
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert refused.data["code"] == "unknown_email_type"

    EmailSwitch.objects.create(type_key="newsletter.campaign")
    cache.clear()
    assert NEWSLETTER_BY_PURCHASES not in _pref_state(client.get(_pref_url()))


def test_turning_every_email_back_on_clears_the_flag_while_objecting():
    customer = UserAccountFactory(num_addresses=0)
    opt_out_of_marketing(
        optout.address_hash(customer.email),
        account_pk=customer.pk,
        source=EmailOptOut.Source.LINK,
    )
    email_keys = {
        t.key
        for t in registry.all_types()
        if t.opt_out_applies and not t.by_topic
    }

    set_marketing_preferences(
        customer.pk, choices=dict.fromkeys(email_keys, True)
    )

    customer.refresh_from_db()
    assert customer.marketing_opted_out_at is None
    assert optout.is_choosing_by_purchases_refused(customer.email)
    every = EmailOptOut.objects.get()
    assert every.type_key == EVERY_MARKETING_TYPE
    assert every.except_types == sorted(email_keys)
    assert opt_out_of_marketing(
        optout.address_hash(customer.email),
        account_pk=customer.pk,
        source=EmailOptOut.Source.STAFF,
    )
