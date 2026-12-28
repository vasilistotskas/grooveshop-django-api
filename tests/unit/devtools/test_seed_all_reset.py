"""``seed_all --reset-apps`` removes rows for good.

A soft-delete model's own queryset only marks its rows deleted, so a reset
through it left every product and builder document behind, flagged.
"""

from __future__ import annotations

import io

import pytest
from django.core.management import call_command
from django.core.management.color import no_style

from devtools.utils.seed_reset import ResetManager
from order.exceptions import OrderDeletionError
from order.factories.order import OrderFactory
from order.models.order import Order
from product.factories.product import ProductFactory
from product.models.product import Product
from tag.factories.tag import TagFactory
from tag.models import Tag

pytestmark = pytest.mark.django_db


def test_a_reset_removes_soft_delete_rows_for_good():
    ProductFactory(num_images=0, num_reviews=0)
    ProductFactory(num_images=0, num_reviews=0).delete()

    ResetManager(io.StringIO(), no_style()).reset_apps_data(["product"])

    assert not Product._base_manager.exists()


def test_a_seed_reset_cannot_wipe_a_stores_orders():
    order = OrderFactory(num_order_items=0)

    with pytest.raises(OrderDeletionError):
        ResetManager(io.StringIO(), no_style()).reset_apps_data(["order"])

    assert Order.objects.filter(pk=order.pk).exists()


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
