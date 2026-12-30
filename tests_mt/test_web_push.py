import pytest
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)
from py_vapid import Vapid02

from notification import tasks
from notification.enum import NotificationTypeEnum
from notification.services import create_user_notification
from tenant.lifecycle import export_tenant_data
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
        device.p256dh,
        device.auth,
        mt_tenant.vapid_private_key,
    ):
        assert secret not in dump


@pytest.mark.django_db
def test_a_platform_account_is_deactivated_where_no_store_keeps_devices():
    with schema_context(get_public_schema_name()):
        user = UserAccountFactory()
        user.is_active = False
        user.save()
