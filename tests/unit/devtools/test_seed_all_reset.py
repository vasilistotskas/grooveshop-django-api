"""``seed_all --reset-apps`` removes rows for good.

A soft-delete model's own queryset only marks its rows deleted, so a reset
through it left every product and builder document behind, flagged.
"""

from __future__ import annotations

import io

import pytest
from django.apps import apps
from django.conf import settings
from django.core.management import CommandError, call_command
from django.core.management.color import no_style
from django.db import connection
from django_tenants.routers import TenantSyncRouter
from django_tenants.utils import get_public_schema_name, schema_context

from devtools.utils.seed_reset import ResetManager
from order.factories.order import OrderFactory
from order.models.order import Order
from product.factories.product import ProductFactory
from product.models.product import Product
from tag.factories.tag import TagFactory
from tag.models import Tag
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db


def test_a_reset_removes_soft_delete_rows_for_good(demo_tenant):
    ProductFactory(num_images=0, num_reviews=0)
    ProductFactory(num_images=0, num_reviews=0).delete()

    ResetManager(io.StringIO(), no_style()).reset_apps_data(["product"])

    assert not Product._base_manager.exists()


@pytest.mark.parametrize(
    "reset",
    [
        lambda manager: manager.reset_apps_data(["tag", "order"]),
        lambda manager: manager.reset_all_data(),
    ],
    ids=["reset-apps", "reset"],
)
def test_a_reset_of_a_store_with_orders_of_its_own_deletes_nothing(
    reset, bind_tenant_and_schema
):
    bind_tenant_and_schema(store_tenant("real_store"))
    tag = TagFactory()
    order = OrderFactory(num_order_items=0)

    with pytest.raises(CommandError) as refused:
        reset(ResetManager(io.StringIO(), no_style()))

    assert str(refused.value) == (
        f"Store {connection.schema_name!r} is not a demo store (its is_demo "
        "setting is off) and has orders of its own, which are tax records; "
        "nothing was deleted. Reset a demo store instead, or, if this one "
        "takes no real orders, turn on is_demo (Demo Store) on its page in "
        "the platform admin and run the reset again."
    )
    assert list(Tag.objects.values_list("pk", flat=True)) == [tag.pk]
    assert list(Order.objects.values_list("pk", flat=True)) == [order.pk]


def _seed_all_tag(demo_tenant, out, *flags):
    """``seed_all`` over the ``tag`` app alone, creating no rows itself."""
    call_command(
        "seed_all",
        "--schema",
        demo_tenant.schema_name,
        "--apps",
        "tag",
        "--count",
        "0",
        *flags,
        stdout=out,
        no_color=True,
    )


def test_the_command_reports_a_reset_on_the_stream_it_was_called_with(
    demo_tenant,
):
    """``BaseCommand.execute`` replaces ``self.stdout`` with the caller's
    ``stdout=``, so a reset built before that wrote to the old stream."""
    TagFactory()
    out = io.StringIO()

    _seed_all_tag(demo_tenant, out, "--reset-apps", "tag")

    assert "  Deleted 1 Tag records from tag\n" in out.getvalue()
    assert not Tag.objects.exists()


@pytest.mark.parametrize("flag", [["--reset-apps", "tag"], ["--reset"]])
def test_a_dry_run_resets_nothing(demo_tenant, flag):
    TagFactory()
    out = io.StringIO()

    _seed_all_tag(demo_tenant, out, "--dry-run", *flag)

    assert Tag.objects.count() == 1
    assert "Dry run: would reset" in out.getvalue()
    assert "Deleted" not in out.getvalue()


def test_reset_selects_only_store_models_across_the_registry():
    manager = ResetManager(io.StringIO(), no_style())
    in_list = TenantSyncRouter().app_in_list
    expected = {
        model
        for model in apps.get_models()
        if in_list(model._meta.app_label, settings.TENANT_APPS)
        and not in_list(model._meta.app_label, settings.SHARED_APPS)
        and not model.__name__.endswith("Translation")
    }
    assert {
        model
        for model in apps.get_models()
        if manager._should_reset_model(model)
    } == expected


@pytest.mark.parametrize("app", ["tenant", "user", "auth"])
@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_shared_app_refuses_the_whole_list(demo_tenant, app, flags):
    tag = TagFactory()
    with pytest.raises(CommandError) as refused:
        _seed_all_tag(
            demo_tenant, io.StringIO(), "--reset-apps", f"tag,{app}", *flags
        )
    assert str(refused.value) == (
        f"Seeding failed: Cannot reset app '{app}': it is not a store-only app."
    )
    assert list(Tag.objects.values_list("pk", flat=True)) == [tag.pk]


@pytest.mark.parametrize("all_apps", [True, False])
def test_reset_refuses_public_before_reading_orders(all_apps):
    manager = ResetManager(io.StringIO(), no_style())
    with (
        schema_context(get_public_schema_name()),
        pytest.raises(CommandError) as refused,
    ):
        if all_apps:
            manager.reset_all_data()
        else:
            manager.reset_apps_data(["tag"])
    assert str(refused.value) == (
        "Cannot reset the public schema. Pass --schema with a store name."
    )
