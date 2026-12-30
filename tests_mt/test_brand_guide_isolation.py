"""Multi-tenant isolation of ``GET /api/v1/agent/internal/brand-guide``.

The gateway resolves the store from the request host, so store A's brand
guide (and its ``CHAT_BRAND_GUIDE_ENABLED`` switch) can never bleed into
store B's response.
"""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework import status

from builder.models import BrandGuide, FormOfAddress
from tenant.models import TenantDomain
from tests.utils.store_settings import switch_store_settings

SECRET = "gateway-secret"


@pytest.mark.django_db
def test_another_stores_brand_guide_never_comes_back(
    mt_tenant, mt_tenant_b, settings
):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    host_a = TenantDomain.objects.get(tenant=mt_tenant, is_primary=True).domain
    host_b = TenantDomain.objects.get(
        tenant=mt_tenant_b, is_primary=True
    ).domain

    mt_tenant.default_locale = "el"
    mt_tenant.available_locales = ["el"]
    mt_tenant.save(update_fields=["default_locale", "available_locales"])

    mt_tenant_b.default_locale = "el"
    mt_tenant_b.available_locales = ["el"]
    mt_tenant_b.save(update_fields=["default_locale", "available_locales"])

    with schema_context(mt_tenant.schema_name):
        switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
        BrandGuide.objects.create(
            form_of_address=FormOfAddress.FORMAL,
            never_translate=["StoreA"],
            languages={
                "el": {
                    "about": "Κατάστημα Α.",
                    "tone": "Επίσημος τόνος Α.",
                    "avoid": "Μυστικό Α.",
                    "examples": ["Καλώς ήρθατε στο Α."],
                }
            },
            revision=4,
        )

    with schema_context(mt_tenant_b.schema_name):
        switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=False)
        BrandGuide.objects.create(
            form_of_address=FormOfAddress.INFORMAL,
            never_translate=["StoreB"],
            languages={
                "el": {
                    "about": "Κατάστημα Β.",
                    "tone": "Φιλικός τόνος Β.",
                    "avoid": "Μυστικό Β.",
                    "examples": ["Γεια σου από το Β."],
                }
            },
            revision=7,
        )

    url = reverse("agent-internal-brand-guide")
    headers = {"X-Internal-Token": SECRET}
    client = Client()

    resp_a = client.get(url, headers=headers, HTTP_HOST=host_a)
    resp_b_off = client.get(url, headers=headers, HTTP_HOST=host_b)

    assert resp_a.status_code == status.HTTP_200_OK
    assert resp_a.json() == {
        "enabled": True,
        "revision": 4,
        "formOfAddress": "formal",
        "neverTranslate": ["StoreA"],
        "languages": {
            "el": {
                "about": "Κατάστημα Α.",
                "tone": "Επίσημος τόνος Α.",
                "examples": ["Καλώς ήρθατε στο Α."],
            }
        },
    }
    assert resp_b_off.status_code == status.HTTP_200_OK
    assert resp_b_off.json() == {"enabled": False}

    with schema_context(mt_tenant_b.schema_name):
        switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)

    resp_b_on = client.get(url, headers=headers, HTTP_HOST=host_b)
    assert resp_b_on.status_code == status.HTTP_200_OK
    assert resp_b_on.json() == {
        "enabled": True,
        "revision": 7,
        "formOfAddress": "informal",
        "neverTranslate": ["StoreB"],
        "languages": {
            "el": {
                "about": "Κατάστημα Β.",
                "tone": "Φιλικός τόνος Β.",
                "examples": ["Γεια σου από το Β."],
            }
        },
    }
