import pytest
from django.conf import settings as django_settings
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)
from py_vapid import Vapid02

from notification import tasks
from notification.enum import NotificationTypeEnum
from notification.models import PushSubscription
from notification.services import create_user_notification
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.lifecycle import export_tenant_data
from tenant.models import Tenant, TenantDomain
from tenant.validators import generate_vapid_keys
from tests.utils.admin_forms import browser_posts
from tests.utils.push import Browser, push_service
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory


@pytest.mark.django_db
def test_only_the_subscribing_stores_key_signs_the_request(
    mt_tenant, mt_tenant_b
):
    assert mt_tenant.vapid_public_key != mt_tenant_b.vapid_public_key
    for store in (mt_tenant, mt_tenant_b):
        with tenant_context(store):
            switch_store_settings(
                WEB_PUSH_ENABLED=True, CUSTOMER_ACCOUNTS_ENABLED=True
            )
            user = UserAccountFactory()
            device = Browser().register(user)
            row = create_user_notification(
                user,
                notification_type=NotificationTypeEnum.ORDER_CREATED,
                translations={
                    "en": {"title": "Order placed", "message": "Thanks"}
                },
            )
            assert row
        with push_service(lambda request: (201, {})) as sent:
            tasks.send_web_push.apply(
                args=[str(row.uuid), device.pk],
                headers={"_schema_name": store.schema_name},
                throw=True,
            )
        [(request, _)] = sent
        signature = request.headers["Authorization"]
        assert Vapid02.verify(signature)
        assert signature.split(",k=")[1] == store.vapid_public_key


@pytest.mark.django_db
def test_another_key_pair_ends_the_devices_of_its_store_alone(
    mt_tenant, mt_tenant_b
):
    for store in (mt_tenant, mt_tenant_b):
        with tenant_context(store):
            Browser().register(UserAccountFactory())
    replaced = Tenant.objects.get(pk=mt_tenant.pk)
    replaced.vapid_private_key, replaced.vapid_public_key = (
        generate_vapid_keys()
    )

    replaced.save(update_fields=["vapid_private_key", "vapid_public_key"])

    with tenant_context(mt_tenant):
        assert PushSubscription.objects.count() == 0
    with tenant_context(mt_tenant_b):
        assert PushSubscription.objects.count() == 1


@pytest.mark.django_db
def test_the_offboarding_dump_holds_no_way_to_write_to_a_device(
    mt_tenant, settings, tmp_path
):
    settings.PRIVATE_MEDIA_ROOT = str(tmp_path)
    with tenant_context(mt_tenant):
        user = UserAccountFactory()
        device = Browser().register(user)

    with open(export_tenant_data(mt_tenant), encoding="utf-8") as handle:
        dump = handle.read()

    assert user.email in dump
    # A row without its address could not be restored.
    assert "notification.pushsubscription" not in dump
    for secret in (
        device.endpoint,
        device.digest,
        device.session_key,
        device.p256dh,
        device.auth,
        mt_tenant.vapid_private_key,
    ):
        assert secret not in dump


@pytest.mark.django_db
def test_a_platform_account_is_deactivated_where_no_store_keeps_devices(
    mt_public_tenant,
):
    """Through the platform host: there the bound tenant is the real public
    row, and no table of devices exists."""
    with schema_context(get_public_schema_name()):
        TenantDomain.objects.get_or_create(
            domain="platform-push-mt.test",
            defaults={"tenant": mt_public_tenant, "is_primary": True},
        )
        operator = UserAccountFactory(admin=True)
        leaver = UserAccountFactory(is_staff=True)
        client = TenantClient(mt_public_tenant)
        client.force_login(operator, backend=PLATFORM_STAFF_BACKEND_PATH)
    client.raise_request_exception = False
    page = reverse(
        "platform_admin:user_useraccount_change",
        args=[leaver.pk],
        urlconf=django_settings.PUBLIC_SCHEMA_URLCONF,
    )
    posts = browser_posts(client.get(page))
    assert posts.pop("is_active") == ["on"]

    response = client.post(page, posts)

    assert response.status_code == 302
    with schema_context(get_public_schema_name()):
        leaver.refresh_from_db()
        assert leaver.is_active is False
