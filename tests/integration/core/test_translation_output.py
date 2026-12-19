"""A stored translation in a language the deployment does not serve stays
out of the answer.

parler-rest's ``TranslatedFieldsField.to_representation`` returns every
stored row. The API document closes ``translations`` to the served
languages (``core.api.schema.generate_schema_multi_lang``), so a stray row
(one stored before ``to_internal_value`` checked the codes, or a language
since removed) must not be served.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from blog.factories.category import BlogCategoryFactory
from blog.models.category import BlogCategory
from core.utils.i18n import available_language_codes

pytestmark = pytest.mark.django_db


def test_a_stray_language_row_is_not_served():
    category = BlogCategoryFactory()
    translation_model = BlogCategory._parler_meta.root_model
    translation_model.objects.create(
        master=category, language_code="xx", name="stray"
    )

    response = APIClient().get(
        reverse("blog-category-detail", args=[category.pk])
    )

    assert response.status_code == 200
    assert set(response.json()["translations"]) == set(
        available_language_codes()
    )
