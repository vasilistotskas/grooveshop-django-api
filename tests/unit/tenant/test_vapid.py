from importlib import import_module
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.apps import apps
from django.core import serializers
from django.db import connection, transaction
from django_tenants.utils import get_public_schema_name
from py_vapid import Vapid02
from py_vapid.utils import b64urlencode

from core.db.encrypted_fields import decrypt_value
from notification.models.push import PushSubscription
from tenant.models import Tenant
from tenant.serializers import TenantConfigSerializer
from tenant.validators import generate_vapid_keys
from tests.utils.concurrency import in_thread
from tests.utils.push import Browser
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory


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
    assert store.vapid_private_key not in serializers.serialize("json", [store])
    assert "vapid_private_key" not in serializers.serialize("json", [store])
    assert "vapid_private_key" not in TenantConfigSerializer(store).data
    assert TenantConfigSerializer(store).data["vapid_public_key"] == ""
    switch_store_settings(WEB_PUSH_ENABLED=True)
    assert TenantConfigSerializer(store).data["vapid_public_key"] == public
    switch_store_settings(CUSTOMER_ACCOUNTS_ENABLED=False)
    assert TenantConfigSerializer(store).data["vapid_public_key"] == ""


@pytest.mark.django_db
def test_existing_stores_get_distinct_pairs_once():
    first = store_tenant("pre_push_one")
    second = store_tenant("pre_push_two")
    Tenant.objects.filter(pk__in=[first.pk, second.pk]).update(
        vapid_private_key="", vapid_public_key=""
    )
    migration = import_module(
        "tenant.migrations.0092_vapid_keys_of_existing_stores"
    )
    migration.provision(apps, None)
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.vapid_public_key and second.vapid_public_key
    assert first.vapid_public_key != second.vapid_public_key
    assert first.vapid_private_key != second.vapid_private_key
    migration.provision(apps, None)
    assert (
        Tenant.objects.get(pk=first.pk).vapid_private_key
        == first.vapid_private_key
    )


def _without_a_pair(name: str, **left) -> Tenant:
    """A store as a staging refresh leaves it, or with half a pair."""
    store = store_tenant(name)
    blank = {"vapid_private_key": "", "vapid_public_key": ""}
    Tenant.objects.filter(pk=store.pk).update(**{**blank, **left})
    return Tenant.objects.get(pk=store.pk)


def _pair(store: Tenant) -> tuple[str, str]:
    row = Tenant.objects.get(pk=store.pk)
    return row.vapid_private_key, row.vapid_public_key


def _public_key_of(private_key: str) -> str:
    return b64urlencode(
        Vapid02.from_pem(private_key.encode()).public_key.public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
    )


@pytest.mark.django_db
@pytest.mark.parametrize("fields", [None, ["store_name"]])
@pytest.mark.parametrize("left", [{}, {"vapid_public_key": "half"}])
def test_a_save_gives_a_store_the_pair_it_lacks(fields, left):
    store = _without_a_pair("push_repaired", **left)
    generation = store.cache_generation
    store.store_name = "Renamed"

    store.save(update_fields=fields)

    private, public = _pair(store)
    assert public == _public_key_of(private)
    assert (store.vapid_private_key, store.vapid_public_key) == (
        private,
        public,
    )
    row = Tenant.objects.get(pk=store.pk)
    assert row.store_name == "Renamed"
    # The storefront's cached copy of the store holds the public key.
    assert row.cache_generation == generation + 1


@pytest.mark.django_db
def test_a_save_of_nothing_makes_no_pair():
    store = _without_a_pair("push_untouched")

    store.save(update_fields=[])

    assert _pair(store) == ("", "")


@pytest.mark.django_db
def test_the_platforms_own_row_gets_no_pair():
    platform, _ = Tenant.objects.get_or_create(
        schema_name=get_public_schema_name(),
        defaults={
            "name": "Platform",
            "slug": "platform",
            "owner_email": "platform@example.com",
            "store_name": "Platform",
        },
    )

    platform.save()

    assert _pair(platform) == ("", "")


@pytest.mark.django_db(transaction=True)
def test_of_two_saves_at_once_one_makes_the_pair():
    first = _without_a_pair("push_twice")
    second = Tenant.objects.get(pk=first.pk)
    failures: list[BaseException] = []

    with transaction.atomic():
        first.save()
        saving = in_thread(second.save, failures)
        assert saving.blocked_within(30), failures
    saving.finish(30)

    assert failures == []
    made = (first.vapid_private_key, first.vapid_public_key)
    assert (second.vapid_private_key, second.vapid_public_key) == made
    assert _pair(first) == made


@pytest.mark.django_db
def test_another_pair_and_the_end_of_its_devices_are_one_step():
    store = store_tenant("push_replaced")
    before = _pair(store)
    device = Browser().register(UserAccountFactory())
    store.vapid_private_key, store.vapid_public_key = generate_vapid_keys()

    with (
        patch(
            "django.db.models.query.QuerySet.delete", side_effect=RuntimeError
        ),
        pytest.raises(RuntimeError),
    ):
        store.save(update_fields=["vapid_private_key", "vapid_public_key"])

    assert _pair(store) == before
    assert PushSubscription.objects.filter(pk=device.pk).exists()

    store.save(update_fields=["vapid_private_key", "vapid_public_key"])

    assert _pair(store) == (store.vapid_private_key, store.vapid_public_key)
    assert _pair(store) != before
    assert not PushSubscription.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("fields", [None, ["store_name"]])
def test_a_save_that_keeps_the_pair_keeps_the_devices(fields):
    store = store_tenant("push_kept")
    device = Browser().register(UserAccountFactory())

    store.save(update_fields=fields)

    assert PushSubscription.objects.get() == device
