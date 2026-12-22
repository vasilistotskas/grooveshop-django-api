"""The store the action permission tests sign its staff into."""

from __future__ import annotations

import pytest

from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)


@pytest.fixture
def store():
    tenant = store_tenant(
        "action_permissions",
        acs_api_key="KEY",
        acs_company_id="COMPANY",
        acs_company_password="PASSWORD",
        acs_user_id="USER",
        acs_user_password="USER-PASSWORD",
        acs_billing_code="BILLING",
    )
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)
