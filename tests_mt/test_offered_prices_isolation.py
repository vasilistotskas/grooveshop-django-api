"""Each store records its own offers and runs its own catalogue sweep,
even when both stores have a product with the same id."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django_tenants.utils import tenant_context
from extra_settings.models import Setting

from core.models import SweepCursor
from product.factories.product import ProductFactory
from product.models import Product, ProductOfferSpell
from promotion import offer_sync
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import OfferPeriod, Promotion
from promotion.tasks import (
    record_catalogue_prices_task,
    reindex_offer_products_task,
)
from tenant.models import Tenant

pytestmark = pytest.mark.django_db

PK = 987_002


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b):
    stores = (mt_tenant, mt_tenant_b)
    before = {}
    rows = Tenant.objects.filter(pk__in=[tenant.pk for tenant in stores])
    plans = dict(rows.values_list("pk", "promotions_enabled"))
    rows.update(promotions_enabled=True)
    for tenant in stores:
        tenant.refresh_from_db()
        with tenant_context(tenant):
            cache.clear()
            setting = Setting.objects.get(name="PROMOTIONS_ENABLED")
            before[tenant.schema_name] = setting.value_bool
            setting.value_bool = True
            setting.save()
            ProductFactory(
                pk=PK,
                sku="mt-offered",
                price=Decimal("10.00"),
                discount_percent=Decimal(0),
                stock=2,
                active=True,
                num_images=0,
                num_reviews=0,
            )
    yield stores
    for tenant in stores:
        with tenant_context(tenant):
            Promotion.objects.all().delete()
            OfferPeriod.objects.all().delete()
            Product.objects.filter(pk=PK).delete()
            setting = Setting.objects.get(name="PROMOTIONS_ENABLED")
            setting.value_bool = before[tenant.schema_name]
            setting.save()
            cache.clear()
    for tenant in stores:
        Tenant.objects.filter(pk=tenant.pk).update(
            promotions_enabled=plans[tenant.pk]
        )
        tenant.refresh_from_db()
    SweepCursor.objects.filter(
        schema_name__in=[tenant.schema_name for tenant in stores]
    ).delete()


def _code() -> None:
    """The code 20% off the whole order, recorded by no run."""
    with patch.object(reindex_offer_products_task, "apply_async"):
        promotion = PromotionFactory(
            trigger=PromotionTrigger.CODE,
            target_scope=TargetScope.ORDER,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(20),
        )
        PromotionCodeFactory(promotion=promotion)


def _recorded(tenant) -> int:
    with tenant_context(tenant):
        return ProductOfferSpell.objects.count()


def test_a_run_of_one_store_waits_for_no_other_and_touches_none(
    two_stores, django_capture_on_commit_callbacks
):
    first, second = two_stores
    published: list[tuple[str, dict]] = []
    for tenant in two_stores:
        with tenant_context(tenant):
            _code()

    with patch.object(
        record_catalogue_prices_task,
        "apply_async",
        side_effect=lambda args=None, kwargs=None, **options: published.append(
            (options["headers"]["_schema_name"], kwargs)
        ),
    ):
        for tenant in two_stores:
            with tenant_context(tenant):
                with django_capture_on_commit_callbacks(execute=True):
                    offer_sync.request_catalogue_run()

    assert [schema for schema, _kwargs in published] == [
        first.schema_name,
        second.schema_name,
    ]
    schema, kwargs = published[1]
    # As a worker gets it, on whatever schema the last task left.
    with tenant_context(first):
        record_catalogue_prices_task.apply_async(
            kwargs=kwargs, headers={"_schema_name": schema}
        )
    assert (_recorded(first), _recorded(second)) == (0, 1)


def test_what_a_promotion_offers_is_noted_in_its_store(
    two_stores, django_capture_on_commit_callbacks
):
    """By the store's own plan, whatever store the connection is in once the
    change commits."""
    _first, second = two_stores
    Tenant.objects.filter(pk=second.pk).update(promotions_enabled=False)
    second.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        for tenant in two_stores:
            with tenant_context(tenant):
                _code()

    noted = []
    for tenant in two_stores:
        with tenant_context(tenant):
            noted.append(
                list(OfferPeriod.objects.values_list("promotion_id", flat=True))
                == list(Promotion.objects.values_list("pk", flat=True))
            )
    assert noted == [True, False]
    with tenant_context(second):
        assert not OfferPeriod.objects.exists()
