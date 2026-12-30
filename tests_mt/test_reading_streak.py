import pytest
from django_tenants.utils import tenant_context

from loyalty import reading
from loyalty.models import PointsTransaction
from tests.utils.referrals import shopper
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)


@pytest.mark.django_db
def test_same_reader_in_two_stores(mt_tenant, mt_tenant_b, monkeypatch):
    for store, points in ((mt_tenant, 9), (mt_tenant_b, 4)):
        monkeypatch.setattr(store, "loyalty_enabled", True)
        with tenant_context(store):
            switch_store_settings(
                LOYALTY_ENABLED=True, CUSTOMER_ACCOUNTS_ENABLED=True
            )
            set_store_setting_int("LOYALTY_STREAK_POINTS", points)
            set_store_setting_int("LOYALTY_STREAK_DAYS", 1)
            user = shopper("reader@example.com")
            terms = reading.current_terms()
            assert terms is not None
            reading.record_read(user, terms)
    for store, points in ((mt_tenant, 9), (mt_tenant_b, 4)):
        with tenant_context(store):
            assert list(
                PointsTransaction.objects.filter(
                    user__email="reader@example.com"
                ).values_list("points", flat=True)
            ) == [points]
