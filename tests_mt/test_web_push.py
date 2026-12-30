import pytest
from django_tenants.utils import tenant_context
from py_vapid import Vapid02

from notification import tasks
from notification.enum import NotificationTypeEnum
from notification.services import create_user_notification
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
