"""What everybody is offered is recorded in the store whose promotion it is:
the run over every product (its lease, its slices), and the first rows of
``OfferPeriod`` with the switch and the plan that date them. A product of each
store has the same id."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, transaction
from django.utils import timezone
from django_tenants.utils import schema_context, tenant_context
from extra_settings.models import Setting

from core.db.serving_migrations import release_keys, write_record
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
from promotion.offer_periods import record_offer_periods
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
            LogEntry.objects.all().delete()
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


def _code() -> Promotion:
    """The code 20% off the whole order, recorded by no run."""
    with patch.object(reindex_offer_products_task, "apply_async"):
        promotion = PromotionFactory(
            trigger=PromotionTrigger.CODE,
            target_scope=TargetScope.ORDER,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(20),
        )
        PromotionCodeFactory(promotion=promotion)
    return promotion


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


def _as_offered_for_days(tenant, days: int) -> datetime:
    """The store's code and its switch, both as old as that."""
    then = timezone.now() - timedelta(days=days)
    with tenant_context(tenant):
        promotion = _code()
        Promotion.objects.update(created_at=then, updated_at=then)
        promotion.codes.update(updated_at=then)
        setting = Setting.objects.get(name="PROMOTIONS_ENABLED")
        LogEntry.objects.create(
            user_id=1,
            content_type=ContentType.objects.get_for_model(Setting),
            object_id=str(setting.pk),
            object_repr=setting.name,
            action_flag=CHANGE,
            action_time=then,
        )
    return then


@pytest.fixture
def plan_history():
    """The rows a store's saves left are replaced for the test."""

    def write(tenant, *rows: tuple[datetime, bool]) -> None:
        tenant.history.all().delete()
        for at, enabled in rows:
            tenant.promotions_enabled = enabled
            tenant.history.model.objects.create(
                history_date=at,
                history_type="~",
                **{
                    field.attname: getattr(tenant, field.attname)
                    for field in tenant.history.model.tracked_fields
                },
            )
        tenant.refresh_from_db()

    return write


def _start() -> str:
    out = StringIO()
    call_command("start_offer_periods", all_tenants=True, stdout=out)
    return out.getvalue()


def _since(tenant) -> datetime:
    with tenant_context(tenant):
        return OfferPeriod.objects.get().valid_from


def test_the_first_rows_read_each_store_s_own_switch(two_stores, plan_history):
    first, second = two_stores
    for tenant in two_stores:
        plan_history(tenant)
    then = _as_offered_for_days(first, 10)
    _as_offered_for_days(second, 10)
    with tenant_context(second):
        LogEntry.objects.all().delete()
    before = timezone.now()

    out = _start()

    assert _since(first) == then
    assert _since(second) >= before
    assert out.count("nothing says since when promotions are on") == 1


def test_a_plan_without_promotions_dates_no_offer(two_stores, plan_history):
    """The switch was on all along; the plan came on later, or went off and
    came back."""
    first, second = two_stores
    for tenant in two_stores:
        _as_offered_for_days(tenant, 10)
    now = timezone.now()
    since = now - timedelta(days=4)
    plan_history(first, (now - timedelta(days=60), False), (since, True))
    plan_history(
        second,
        (now - timedelta(days=60), True),
        (now - timedelta(days=6), False),
        (since, True),
        (now - timedelta(days=1), True),
    )

    _start()

    assert [_since(tenant) for tenant in two_stores] == [since, since]


def test_a_store_made_after_the_release_keeps_the_rows_it_has(two_stores):
    """Only ``public`` has a record of the release then."""
    first, _second = two_stores
    _as_offered_for_days(first, 10)
    with tenant_context(first):
        record_offer_periods(as_it_changes=True)
    noted = _since(first)
    with transaction.atomic():
        with schema_context("public"):
            write_record(connection, release_keys(connection))
        with tenant_context(first):
            out = _start()
        transaction.set_rollback(True)

    assert out.startswith(
        "The release that serves keeps what promotions offered"
    )
    assert _since(first) == noted
