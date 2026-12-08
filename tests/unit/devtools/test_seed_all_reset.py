"""``seed_all --reset-apps`` removes rows for good.

A soft-delete model's own queryset only marks its rows deleted, so a reset
through it left every order, product and builder document behind, flagged.
"""

from __future__ import annotations

import io

import pytest
from django.core.management import call_command
from django.core.management.color import no_style

from devtools.utils.seed_reset import ResetManager
from product.factories.product import ProductFactory
from product.models.product import Product

pytestmark = pytest.mark.django_db


def test_a_reset_removes_soft_delete_rows_for_good():
    ProductFactory(num_images=0, num_reviews=0)
    ProductFactory(num_images=0, num_reviews=0).delete()

    ResetManager(io.StringIO(), no_style()).reset_apps_data(["product"])

    assert not Product._base_manager.exists()


def test_the_command_reports_a_reset_on_the_stream_it_was_called_with(
    demo_tenant,
):
    """``BaseCommand.execute`` replaces ``self.stdout`` with the caller's
    ``stdout=``, so a reset built before that wrote to the old stream."""
    out = io.StringIO()

    call_command(
        "seed_all",
        "--schema",
        demo_tenant.schema_name,
        "--apps",
        "tag",
        "--reset-apps",
        "tag",
        "--dry-run",
        stdout=out,
        no_color=True,
    )

    assert "  Deleted 0 Tag records from tag\n" in out.getvalue()
