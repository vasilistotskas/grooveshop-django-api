import pytest
from django.db import connection

from core.db.encrypted_fields import decrypt_value
from tenant.serializers import TenantConfigSerializer
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings


@pytest.mark.django_db
def test_store_keeps_its_pair_and_only_publishes_the_enabled_public_key():
    store = store_tenant("push_keys")
    public = store.vapid_public_key
    assert public and public != store_tenant("push_other").vapid_public_key
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT vapid_private_key_encrypted FROM tenant_tenant WHERE id=%s",
            [store.pk],
        )
        token = cursor.fetchone()[0]
    assert decrypt_value(token) == store.vapid_private_key
    store.save()
    store.refresh_from_db()
    assert store.vapid_public_key == public
    assert decrypt_value(token) == store.vapid_private_key
    assert "vapid_private_key" not in TenantConfigSerializer(store).data
    assert TenantConfigSerializer(store).data["vapid_public_key"] == ""
    switch_store_settings(WEB_PUSH_ENABLED=True)
    assert TenantConfigSerializer(store).data["vapid_public_key"] == public
    switch_store_settings(CUSTOMER_ACCOUNTS_ENABLED=False)
    assert TenantConfigSerializer(store).data["vapid_public_key"] == ""
