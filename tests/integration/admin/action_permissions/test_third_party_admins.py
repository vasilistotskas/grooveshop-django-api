"""No store role works the admins a package registers (dj-stripe, allauth,
knox, ...): dj-stripe's own action URL ran a sync, cancelled a
subscription and its webhook form disabled the store's endpoint at
Stripe, for every store role.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest
import stripe
from django.apps import apps as django_apps
from django.contrib import admin as django_admin
from django.urls import reverse
from djstripe.admin.views import ConfirmCustomAction
from djstripe.enums import APIKeyType
from djstripe.models import Account as StripeAccount
from djstripe.models import APIKey, Subscription, WebhookEndpoint
from djstripe.models import Customer as StripeCustomer

from admin.base import BaseModelAdmin
from tenant.enum import TenantMembershipRole
from tests.integration.admin.action_permissions.support import (
    MODEL_PERMISSIONS,
    STORE_ROLES,
    signed_in,
    staff_holding,
)
from tests.utils.staff import (
    store_staff,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


STRIPE_SECRET = "sk_test_" + "0" * 24


@pytest.fixture
def stripe_http():
    """Stripe at its HTTP layer: every request the SDK makes goes through
    ``stripe.default_http_client``, so none leaves. A list answers empty;
    the subscription and the webhook endpoint answer as Stripe would
    after the cancel and the update."""

    def answer(method, url, headers, post_data=None, **kwargs):
        path = urlsplit(url).path
        if path.endswith("/subscriptions/sub_store"):
            body = {
                "id": "sub_store",
                "object": "subscription",
                "customer": "cus_store",
                "status": "canceled",
                "livemode": False,
                "items": {"object": "list", "data": [], "url": path},
            }
        elif path.endswith("/webhook_endpoints/we_store"):
            body = {
                "id": "we_store",
                "object": "webhook_endpoint",
                "url": "https://api.store.example/stripe/webhook/",
                "status": "disabled",
                "enabled_events": ["*"],
                "livemode": False,
                "metadata": {},
            }
        else:
            body = {"object": "list", "data": [], "has_more": False}
            body["url"] = path
        return json.dumps(body), 200, {}

    client = MagicMock(spec=stripe.HTTPClient)
    # Named in the SDK's telemetry header.
    client.name = "test"
    client.request_with_retries.side_effect = answer
    with patch.object(stripe, "default_http_client", client):
        yield client.request_with_retries


@pytest.fixture
def stripe_account(store):
    """The store's own Stripe account and key, as ``bootstrap_stripe``
    leaves them in its schema."""
    account = StripeAccount.objects.create(id="acct_store", livemode=False)
    APIKey.objects.create(
        type=APIKeyType.secret,
        secret=STRIPE_SECRET,
        livemode=False,
        djstripe_owner_account=account,
    )
    return account


def _stripe_custom_action(model, action_name: str, target: str) -> str:
    """dj-stripe's own action URL: ``action/<action>/<model>/`` under any
    of its admins (``djstripe.admin.actions.CustomActionMixin``)."""
    changelist = reverse(f"admin:djstripe_{model}_changelist")
    return f"{changelist}action/{action_name}/{target}/"


class TestStripeIsThePlatforms:
    """dj-stripe mirrors the store's Stripe account. Only the platform
    reads or works it (the sidebar's "Stripe" menu is a superuser's); the
    store's payments run through its orders. Its admin was open to every
    store role all the same: STAFF held view, add and change on every
    dj-stripe model, and dj-stripe's own action URL checks nothing but
    the admin login."""

    @pytest.mark.parametrize("role", STORE_ROLES)
    def test_no_store_role_syncs_the_stripe_account(
        self, store, stripe_account, stripe_http, role
    ):
        client = signed_in(store_staff(store, role=role))

        response = client.post(
            _stripe_custom_action(
                "customer", "_sync_all_instances", "customer"
            ),
            {"_selected_action": "_sync_all_instances"},
        )

        assert response.status_code == 403
        assert stripe_http.call_count == 0

    @pytest.mark.parametrize("role", STORE_ROLES)
    def test_no_store_role_cancels_a_subscription(
        self, store, stripe_account, stripe_http, role
    ):
        subscription = _subscription(stripe_account)
        client = signed_in(store_staff(store, role=role))

        response = client.post(
            _stripe_custom_action("subscription", "_cancel", "subscription"),
            {"_selected_action": subscription.pk},
        )

        assert response.status_code == 403
        assert stripe_http.call_count == 0

    @pytest.mark.parametrize("role", STORE_ROLES)
    def test_no_store_role_disables_the_webhook(
        self, store, stripe_account, stripe_http, role
    ):
        endpoint = _webhook_endpoint(stripe_account)
        client = signed_in(store_staff(store, role=role))

        response = client.post(
            reverse(
                "admin:djstripe_webhookendpoint_change", args=[endpoint.pk]
            ),
            {"enabled_events": ["*"], "metadata": "{}"},
        )

        assert response.status_code == 403
        assert stripe_http.call_count == 0

    @pytest.mark.parametrize("role", STORE_ROLES)
    @pytest.mark.parametrize(
        "model", ["customer", "subscription", "webhookendpoint", "apikey"]
    )
    def test_no_store_role_opens_a_stripe_page(
        self, store, stripe_account, role, model
    ):
        client = signed_in(store_staff(store, role=role))

        response = client.get(reverse(f"admin:djstripe_{model}_changelist"))

        assert response.status_code == 403

    def test_a_platform_superuser_syncs_the_stripe_account(
        self, store, stripe_account, stripe_http
    ):
        client = signed_in(UserAccountFactory(admin=True))

        response = client.post(
            _stripe_custom_action(
                "customer", "_sync_all_instances", "customer"
            ),
            {"_selected_action": "_sync_all_instances"},
        )

        assert response.status_code == 302
        assert stripe_http.call_count > 0

    @pytest.mark.parametrize(
        "model", ["customer", "subscription", "webhookendpoint"]
    )
    def test_a_stripe_page_is_a_superusers_whatever_else_is_held(
        self, stripe_http, model
    ):
        """No role grants a permission on dj-stripe; one granted by hand
        does not open it either (``StripeMirrorModelAdmin``)."""
        user = staff_holding(
            django_apps.get_model("djstripe", model), *MODEL_PERMISSIONS
        )
        client = signed_in(user)

        page = client.get(reverse(f"admin:djstripe_{model}_changelist"))
        action = client.post(
            _stripe_custom_action(model, "_resync_instances", model),
            {"_selected_action": ["0"]},
        )

        assert (page.status_code, action.status_code) == (403, 403)
        assert stripe_http.call_count == 0


def _third_party_admins() -> dict[str, object]:
    """The admins a package registers on the store site, by model."""
    return {
        model._meta.label: model_admin
        for model, model_admin in django_admin.site._registry.items()
        if not isinstance(model_admin, BaseModelAdmin)
    }


THIRD_PARTY_ADMINS = _third_party_admins()


# Every action dj-stripe's own action URL can run: the handlers of its view.
STRIPE_URL_ACTIONS = sorted(
    name
    for name, value in vars(ConfirmCustomAction).items()
    if name.startswith("_") and not name.startswith("__") and callable(value)
)


def test_the_third_party_walk_finds_them():
    assert len(THIRD_PARTY_ADMINS) > 40
    assert {"_cancel", "_sync_all_instances"} <= set(STRIPE_URL_ACTIONS)


@pytest.mark.parametrize("label", sorted(THIRD_PARTY_ADMINS))
def test_no_store_role_works_a_third_party_admin(store, stripe_http, label):
    """As the OWNER, who holds the most of any store role: the page, each
    of its bulk actions (they run from the changelist) and, on dj-stripe's
    admins, every action of dj-stripe's own URL on this admin's model."""
    model_admin = THIRD_PARTY_ADMINS[label]
    assert isinstance(model_admin, django_admin.ModelAdmin)
    opts = model_admin.model._meta
    changelist = reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist")
    client = signed_in(store_staff(store, role=TenantMembershipRole.OWNER))

    answers = {"page": client.get(changelist).status_code}
    for name in model_admin.actions or ():
        answers[name] = client.post(
            changelist, {"action": name, "_selected_action": ["0"]}
        ).status_code
    if any(
        getattr(url, "name", None) == "djstripe_custom_action"
        for url in model_admin.get_urls()
    ):
        for name in STRIPE_URL_ACTIONS:
            answers[f"action/{name}"] = client.post(
                f"{changelist}action/{name}/{opts.model_name}/",
                {"_selected_action": ["0"]},
            ).status_code

    assert {key: code for key, code in answers.items() if code != 403} == {}
    assert stripe_http.call_count == 0


def _subscription(account) -> Subscription:
    customer = StripeCustomer.objects.create(
        id="cus_store", livemode=False, djstripe_owner_account=account
    )
    return Subscription.objects.create(
        id="sub_store",
        livemode=False,
        djstripe_owner_account=account,
        customer=customer,
        stripe_data={"status": "active"},
    )


def _webhook_endpoint(account):
    return WebhookEndpoint.objects.create(
        id="we_store",
        livemode=False,
        djstripe_owner_account=account,
        url="https://api.store.example/stripe/webhook/",
        secret="whsec_store",
        enabled_events=["*"],
    )
