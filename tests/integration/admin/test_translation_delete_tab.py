"""The delete-translation bin on language tabs follows delete permission.

``django-parler`` sets ``language_tabs.allow_deletion`` solely from
whether the record has more than one translation, leaving the
permission check to the delete view itself (which answers 403).
``TranslatableAdminMixin.get_language_tabs`` clears ``allow_deletion``
whenever ``has_delete_permission(request, obj)`` is false — for STAFF
(no delete permission on any store model) and for records whose own
admin withholds deletion (such as a legal ``ContentPage``).
"""

from __future__ import annotations

import pytest
from django.contrib import admin as django_admin
from django.test import Client
from django.urls import reverse
from parler.admin import TranslatableAdmin
from rest_framework import status

from admin.base import TranslatableAdminMixin
from admin.platform_site import platform_admin_site
from page_config.legal_guard import LEGAL_DOCUMENT_SLUGS
from page_config.models import ContentPage, ContentPageTranslation
from product.factories import ProductFactory
from tag.factories.tag import TagFactory
from tenant.enum import TenantMembershipRole
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)

pytestmark = pytest.mark.django_db

BACKEND = "tenant.auth_backends.PlatformStaffBackend"


@pytest.fixture
def tenant():
    tenant = store_tenant("translation_delete_tab")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


def _client(tenant, role: TenantMembershipRole) -> Client:
    client = Client()
    client.force_login(store_staff(tenant, role=role), backend=BACKEND)
    return client


def _bilingual_tag():
    tag = TagFactory(label="Ετικέτα", active=True)
    tag.set_current_language("en")
    tag.label = "Tag"
    tag.save()
    return tag


def _bilingual_product():
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    product.set_current_language("en")
    product.name = "English product"
    product.save()
    return product


def test_every_registered_translatable_admin_uses_the_mixin():
    bypassed = sorted(
        {
            f"{type(model_admin).__module__}.{type(model_admin).__name__}"
            for site in (django_admin.site, platform_admin_site)
            for model_admin in site._registry.values()
            if isinstance(model_admin, TranslatableAdmin)
            and not isinstance(model_admin, TranslatableAdminMixin)
        }
    )
    assert bypassed == []


@pytest.mark.parametrize(
    ("role", "may_delete"),
    [
        (TenantMembershipRole.STAFF, False),
        (TenantMembershipRole.ADMIN, True),
        (TenantMembershipRole.OWNER, True),
    ],
)
def test_base_translatable_admin_tabs_follow_role_delete_permission(
    tenant, role, may_delete
):
    tag = _bilingual_tag()
    url = reverse("admin:tag_tag_change", args=[tag.pk])

    response = _client(tenant, role).get(url)

    assert response.status_code == status.HTTP_200_OK
    assert response.context["language_tabs"].allow_deletion is may_delete
    html = response.content.decode()
    assert ('href="./delete-translation/el/"' in html) is may_delete
    assert ('href="./delete-translation/en/"' in html) is may_delete


@pytest.mark.parametrize(
    ("role", "may_delete"),
    [
        (TenantMembershipRole.STAFF, False),
        (TenantMembershipRole.ADMIN, True),
        (TenantMembershipRole.OWNER, True),
    ],
)
def test_product_admin_tabs_follow_role_delete_permission(
    tenant, role, may_delete
):
    product = _bilingual_product()
    url = reverse("admin:product_product_change", args=[product.pk])

    response = _client(tenant, role).get(url)

    assert response.status_code == status.HTTP_200_OK
    assert response.context["language_tabs"].allow_deletion is may_delete
    html = response.content.decode()
    assert ('href="./delete-translation/el/"' in html) is may_delete
    assert ('href="./delete-translation/en/"' in html) is may_delete


def test_record_level_delete_refusal_hides_translation_bin_for_owner(tenant):
    slug = min(LEGAL_DOCUMENT_SLUGS)
    page = ContentPage.objects.create(slug=slug, is_published=True)
    for language_code, title in (("el", "Όροι"), ("en", "Terms")):
        ContentPageTranslation.objects.create(
            master=page,
            language_code=language_code,
            title=title,
            body=f"<p>{title}</p>",
        )
    url = reverse("admin:page_config_contentpage_change", args=[page.pk])

    response = _client(tenant, TenantMembershipRole.OWNER).get(url)

    assert response.status_code == status.HTTP_200_OK
    assert response.context["language_tabs"].allow_deletion is False
    html = response.content.decode()
    assert "./delete-translation/" not in html


def test_single_language_record_still_hides_translation_bin_for_owner(tenant):
    tag = TagFactory(label="Μόνο ελληνικά", active=True)
    tag.translations.exclude(language_code="el").delete()
    url = reverse("admin:tag_tag_change", args=[tag.pk])

    response = _client(tenant, TenantMembershipRole.OWNER).get(url)

    assert response.status_code == status.HTTP_200_OK
    assert response.context["language_tabs"].allow_deletion is False
    html = response.content.decode()
    assert "./delete-translation/" not in html
