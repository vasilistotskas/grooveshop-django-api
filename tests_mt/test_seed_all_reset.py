"""A demo reset may only empty the selected store's own tables."""

import io
import re
from pathlib import Path

import pytest
from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django_tenants.utils import schema_context

from devtools.management.commands.seed_all import Command
from devtools.utils.factory_discovery import FactoryDiscovery
from devtools.utils.seed_options import SeedingOptions
from shipping_acs.factories import AcsShipmentFactory
from tag.factories.tag import TagFactory
from tag.models import Tag
from tenant.app_labels import own_store_app_labels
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


def _rows(schema, app_labels):
    """The keys of the rows of ``app_labels``, by model, empty ones left out."""
    with schema_context(schema):
        rows = {
            model._meta.label: sorted(
                model._base_manager.values_list("pk", flat=True)
            )
            for model in apps.get_models()
            if model._meta.app_label in app_labels
        }
    return {label: keys for label, keys in rows.items() if keys}


def _seed_everything(schema, *flags):
    """Run every factory, twice each, and require what was asked of each."""
    command = Command()
    # A factory's sequence starts again in each process the command runs in.
    factories = FactoryDiscovery(
        io.StringIO(), command.style
    ).discover_factories(SeedingOptions())
    for factory_class in factories:
        factory_class.reset_sequence(force=True)
    call_command(
        command,
        "--schema",
        schema,
        "--count",
        "2",
        *flags,
        stdout=io.StringIO(),
    )
    results = command.factory_results
    assert command.total_errors == 0
    assert set(results) == {each.__name__ for each in factories}
    assert {
        name: (result.created, result.requested, result.errors)
        for name, result in results.items()
        # The custom seeds (countries, regions) skip the rows that are there.
        if result.errors
        or (result.created != result.requested and name not in CUSTOM_SEEDS)
    } == {}


CUSTOM_SEEDS = {"CountryFactory", "RegionFactory"}


@pytest.mark.django_db
def test_every_factory_seeds_again_after_each_reset(
    mt_tenant, mt_tenant_b, monkeypatch
):
    schema = mt_tenant.schema_name
    Tenant.objects.filter(pk=mt_tenant.pk).update(is_demo=True)
    store_apps = own_store_app_labels()
    other_store = _rows(mt_tenant_b.schema_name, {*store_apps, "user"})
    monkeypatch.setattr("builtins.input", lambda: "yes")

    _seed_everything(schema)
    with schema_context(schema):
        AcsShipmentFactory(with_voucher=True)
    accounts = _rows(schema, {"user"})["user.UserAccount"]
    for _ in range(2):
        _seed_everything(schema, "--reset")
    call_command(
        "seed_all",
        *("--schema", schema, "--reset", "--apps", "tag", "--count", "0"),
        stdout=io.StringIO(),
    )

    assert _rows(schema, store_apps) == {}
    assert set(accounts) <= set(_rows(schema, {"user"})["user.UserAccount"])
    assert _rows(mt_tenant_b.schema_name, {*store_apps, "user"}) == other_store


@pytest.mark.django_db
def test_the_readme_example_resets_a_seeded_store(mt_tenant):
    schema = mt_tenant.schema_name
    Tenant.objects.filter(pk=mt_tenant.pk).update(is_demo=True)
    readme = (Path(settings.BASE_DIR) / "README.md").read_text()
    [names] = re.findall(r"--reset-apps ([a-z_,]+)", readme)
    _seed_everything(schema)
    assert set(_rows(schema, names.split(","))) > {
        "order.Order",
        "product.Product",
        "tag.Tag",
    }

    call_command(
        "seed_all",
        *("--schema", schema, "--reset-apps", names),
        *("--apps", "tag", "--count", "0"),
        stdout=io.StringIO(),
    )

    assert _rows(schema, names.split(",")) == {}
