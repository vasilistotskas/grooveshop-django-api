"""Presence is per store: a heartbeat on one store is invisible on another.

The cache key function puts the active schema in front of every key, so the
sets and records ``builder.presence`` keeps cannot cross stores.
"""

from __future__ import annotations

import pytest
from django.core.cache import cache
from django.db import transaction
from django_tenants.utils import schema_context

from builder import presence
from builder.services import drafts
from tenant.auth_backends import AGENT_CLIENT_ATTR, PLATFORM_IDENTITY_ATTR
from tenant.enum import TenantMembershipRole
from tests.utils.staff import store_staff

pytestmark = pytest.mark.django_db

HOME = "template:home"


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


def test_a_heartbeat_on_store_a_is_invisible_on_store_b(mt_tenant, mt_tenant_b):
    with schema_context(mt_tenant.schema_name):
        presence.heartbeat(staff=1, name="Maria", documents=[HOME], agent=None)

    with schema_context(mt_tenant_b.schema_name):
        seen = presence.heartbeat(
            staff=2, name="Nikos", documents=[HOME], agent=None
        )

    assert seen == {HOME: []}
    with schema_context(mt_tenant.schema_name):
        seen = presence.heartbeat(
            staff=2, name="Nikos", documents=[HOME], agent=None
        )
    assert [entry["name"] for entry in seen[HOME]] == ["Maria"]


def test_leaving_one_store_leaves_the_other(mt_tenant, mt_tenant_b):
    for tenant in (mt_tenant, mt_tenant_b):
        with schema_context(tenant.schema_name):
            presence.heartbeat(
                staff=1, name="Maria", documents=[HOME], agent=None
            )

    with schema_context(mt_tenant.schema_name):
        presence.leave(1)

    with schema_context(mt_tenant_b.schema_name):
        seen = presence.heartbeat(
            staff=2, name="Nikos", documents=[HOME], agent=None
        )
    assert [entry["name"] for entry in seen[HOME]] == ["Maria"]


def test_an_agent_write_on_store_a_is_invisible_on_store_b(
    mt_tenant, mt_tenant_b
):
    with schema_context(mt_tenant.schema_name):
        presence.record_agent(
            staff=1, name="Maria", agent="Claude", document=HOME
        )

    with schema_context(mt_tenant_b.schema_name):
        seen_b = presence.heartbeat(
            staff=1, name="Maria", documents=[HOME], agent=None
        )
    assert seen_b == {HOME: []}

    with schema_context(mt_tenant.schema_name):
        seen_a = presence.heartbeat(
            staff=1, name="Maria", documents=[HOME], agent=None
        )
    assert [(entry["id"], entry["agent"]) for entry in seen_a[HOME]] == [
        (1, "Claude")
    ]


def test_on_commit_pins_the_stores_schema_when_caller_leaves_before_commit(
    mt_tenant, mt_tenant_b, django_capture_on_commit_callbacks
):
    maria = store_staff(mt_tenant, role=TenantMembershipRole.ADMIN)
    setattr(maria, PLATFORM_IDENTITY_ATTR, True)
    setattr(maria, AGENT_CLIENT_ATTR, "Claude")

    with schema_context(mt_tenant_b.schema_name):
        with django_capture_on_commit_callbacks(execute=True):
            with schema_context(mt_tenant.schema_name):
                with transaction.atomic():
                    drafts._note_agent_presence(maria, HOME)

    with schema_context(mt_tenant_b.schema_name):
        assert presence.heartbeat(
            staff=maria.pk, name="Maria", documents=[HOME], agent=None
        ) == {HOME: []}

    with schema_context(mt_tenant.schema_name):
        seen = presence.heartbeat(
            staff=maria.pk, name="Maria", documents=[HOME], agent=None
        )[HOME]
    assert [(entry["id"], entry["agent"]) for entry in seen] == [
        (maria.pk, "Claude")
    ]
