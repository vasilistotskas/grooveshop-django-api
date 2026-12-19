from __future__ import annotations

import pytest

from settings.database import PUBLIC_SCHEMA_URLCONF
from tests.utils.emails import (  # noqa: F401
    catalogue,
    open_email_gates,
    probe_templates,
)
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)

STORE_INBOX = "owner@store.test"


@pytest.fixture(autouse=True)
def _platform_urlconf(settings):
    """The platform's urlconf, which ``tests/conftest.py`` removes: the
    operators' notice about a store's inbox links to the platform admin
    (``tenant.emails``), and every type here is rendered."""
    settings.PUBLIC_SCHEMA_URLCONF = PUBLIC_SCHEMA_URLCONF


@pytest.fixture
def tenant(settings):
    """A real store row, bound: the switch cache is keyed on its
    generation, which a stand-in does not have."""
    settings.NUXT_BASE_URL = "https://shop.example"
    settings.API_BASE_URL = "https://api.shop.example"
    settings.DEFAULT_FROM_EMAIL = "noreply@platform.test"
    row = store_tenant(
        "emails_store",
        store_name="Acme Gadgets",
        contact_email=STORE_INBOX,
        default_locale="en",
    )
    previous = bind_store_tenant(row)
    yield row
    unbind_store_tenant(previous)
