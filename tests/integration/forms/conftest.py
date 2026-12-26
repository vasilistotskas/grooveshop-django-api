from __future__ import annotations

import uuid
from typing import Any
from unittest import mock

import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient

from builder.models import BuilderDocument, BuilderVersion
from builder.services.drafts import save_draft
from builder.services.publishing import publish
from builder.storefront import clear_catalogue_cache
from tenant.enum import TenantMembershipRole
from tests.utils.builder import FakeCatalogue, reviewed_now
from tests.utils.builder_forms import (
    form,
    form_blocks,
    form_page,
    node,
    options,
)
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)

PAGE = "page:quote"


@pytest.fixture
def tenant():
    tenant = store_tenant("forms_store", available_locales=["el", "en"])
    previous = bind_store_tenant(tenant)
    cache.clear()
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def catalogue(settings):
    """The storefront's catalogue endpoint, with a form in it."""
    settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
    fake = FakeCatalogue(form_blocks())
    clear_catalogue_cache()
    with mock.patch("builder.storefront.requests.get", side_effect=fake.get):
        yield fake
    clear_catalogue_cache()


@pytest.fixture
def owner(tenant):
    return store_staff(tenant, role=TenantMembershipRole.OWNER)


@pytest.fixture
def release(owner, catalogue):
    """Publish a page through the builder's own services; returns the number
    of the version visitors now see."""

    def publish_page(
        content: dict[str, Any],
        *,
        key: str = PAGE,
        i18n: dict[str, Any] | None = None,
    ) -> int:
        stored = BuilderDocument.objects.filter(key=key).first()
        save_draft(
            owner,
            key=key,
            draft=content,
            i18n=i18n or {},
            expected_revision=stored.draft_revision if stored else 0,
        )
        done = publish(owner, keys=[key], reviewed=reviewed_now(key))
        return BuilderVersion.objects.get(pk=done.release.versions[key]).number

    return publish_page


def quote_form(**settings: Any) -> dict[str, Any]:
    return form(
        {
            "full_name": node("input", label="Your name", required=True),
            "eMail": node("input", label="Email", type="email"),
            "topic": node(
                "select",
                options(topic_a="A new roof", topic_b="A repair"),
                label="What is it about?",
            ),
            "news": node("checkbox", label="Call me"),
        },
        **{"name": "Quote request", **settings},
    )


def quote_page(**settings: Any) -> dict[str, Any]:
    return form_page(quote_form(**settings))


ANSWERS = {
    "full_name": "Maria P.",
    "eMail": "maria@example.com",
    "topic": "topic_b",
    "news": True,
}


def body(version: int, **changes: Any) -> dict[str, Any]:
    return {
        "answerId": str(uuid.uuid4()),
        "document": PAGE,
        "version": version,
        "form": "form_1",
        "locale": "el",
        "path": "/quote",
        "values": ANSWERS,
        "trap": "",
        **changes,
    }


def send(payload: Any, client: APIClient | None = None):
    return (client or APIClient()).post(
        reverse("form-answers"), payload, format="json"
    )
