"""A demo reset may only empty the selected store's own tables."""

import io

import pytest
from django.apps import apps
from django.core.management import call_command
from django_tenants.utils import schema_context

from tag.factories.tag import TagFactory
from tag.models import Tag
from tenant.models import Tenant, TenantDomain
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount


@pytest.mark.django_db
def test_reset_leaves_the_other_store_and_its_accounts_intact(
    mt_tenant, mt_tenant_b, monkeypatch
):
    Tenant.objects.filter(pk=mt_tenant.pk).update(is_demo=True)
    other_store = Tenant.objects.filter(pk=mt_tenant_b.pk).values()
    domains = TenantDomain.objects.order_by("pk").values()
    with schema_context(mt_tenant_b.schema_name):
        UserAccountFactory(image=None)
        accounts = list(UserAccount.objects.order_by("pk").values())
        other_tag = TagFactory()

    with schema_context(mt_tenant.schema_name):
        customer = UserAccountFactory(image=None)
        tag = TagFactory()
        translations = apps.get_model("tag", "TagTranslation").objects.filter(
            master_id=tag.pk
        )
        assert translations.exists()

    before = other_store.get(), list(domains)
    monkeypatch.setattr("builtins.input", lambda: "yes")
    call_command(
        "seed_all",
        "--schema",
        mt_tenant.schema_name,
        "--reset",
        "--apps",
        "tag",
        "--count",
        "0",
        stdout=io.StringIO(),
    )

    assert (other_store.get(), list(domains.all())) == before
    with schema_context(mt_tenant.schema_name):
        assert not Tag.objects.filter(pk=tag.pk).exists()
        assert not translations.exists()
        assert UserAccount.objects.filter(pk=customer.pk).exists()
    with schema_context(mt_tenant_b.schema_name):
        assert list(UserAccount.objects.order_by("pk").values()) == accounts
        assert Tag.objects.filter(pk=other_tag.pk).exists()
