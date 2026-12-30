"""A blog category's own title, meta description, keywords, intro and
footer text (django#1081): per language, on the translations row, as the
product category's are.

The two texts are ``RichTextField``s, so the policy in
``core.utils.sanitize`` holds on every write path: the model save, the
API and the admin form.
"""

from __future__ import annotations

from unittest import mock

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import Client
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.models.category import BlogCategory
from builder.storefront import clear_catalogue_cache
from core.fields.rich_text import RichTextField
from core.models import SeoTranslationModel
from tests.utils import TestURLFixerMixin
from tests.utils.admin_forms import shown_by
from tests.utils.builder import FakeCatalogue
from tests.utils.model_fields import model_field
from user.factories.account import UserAccountFactory

SEO_FIELDS = ("seo_title", "seo_description", "seo_keywords")

EL = {
    "name": "Ασφάλεια",
    "intro_text": "<p>Όλα για την <strong>ασφάλεια</strong>.</p>",
    "footer_text": "<h2>Συχνές ερωτήσεις</h2><p>Τι είναι το VPN;</p>",
    "seo_title": "Ασφάλεια στο διαδίκτυο",
    "seo_description": "Οδηγοί ασφάλειας για κάθε χρήστη.",
    "seo_keywords": "ασφάλεια, vpn",
}
EN = {
    "name": "Security",
    "intro_text": "<p>Everything about <em>security</em>.</p>",
    "footer_text": "<h2>FAQ</h2><p>What is a VPN?</p>",
    "seo_title": "Online security",
    "seo_description": "Security guides for every user.",
    "seo_keywords": "security, vpn",
}


def _category(slug: str = "security") -> BlogCategory:
    category = BlogCategory.objects.get(pk=BlogCategoryFactory(slug=slug).pk)
    for language, values in (("el", EL), ("en", EN)):
        category.set_current_language(language)
        for name, value in values.items():
            setattr(category, name, value)
    category.save()
    return category


def _stored(category: BlogCategory, language: str) -> dict[str, str | None]:
    row = category.translations.get(language_code=language)
    return {name: getattr(row, name) for name in EL}


class BlogCategoryModelTextTestCase(APITestCase):
    def test_the_fields_are_translated(self):
        translated = set(BlogCategory._parler_meta.get_translated_fields())

        assert {
            "name",
            "description",
            "intro_text",
            "footer_text",
            *SEO_FIELDS,
        } <= translated

    def test_the_seo_fields_are_the_shared_set(self):
        model = BlogCategory._parler_meta.root_model
        for name in SEO_FIELDS:
            shared = model_field(SeoTranslationModel, name)
            own = model_field(model, name)
            assert type(own) is type(shared)
            assert own.max_length == shared.max_length
            # The columns join a table the serving release inserts into
            # without them: the database supplies the empty default.
            assert own.db_default == ""

    def test_the_texts_are_rich_text(self):
        model = BlogCategory._parler_meta.root_model

        for name in ("intro_text", "footer_text"):
            field = model._meta.get_field(name)
            assert isinstance(field, RichTextField)
            assert (
                field.null,
                field.blank,
                field.default,
                field.db_default,
            ) == (
                False,
                True,
                "",
                "",
            )

    def test_each_language_keeps_its_own_values(self):
        category = _category()

        assert _stored(category, "el") == EL
        assert _stored(category, "en") == EN

    def test_a_category_without_them_has_empty_seo_and_empty_texts(self):
        category = BlogCategoryFactory(slug="plain")

        row = category.translations.first()
        assert row is not None

        assert (row.intro_text, row.footer_text) == ("", "")
        assert (row.seo_title, row.seo_description, row.seo_keywords) == (
            "",
            "",
            "",
        )

    def test_a_text_keeps_the_markup_the_policy_allows(self):
        category = BlogCategoryFactory(slug="kept")
        category.set_current_language("en")
        category.intro_text = (
            '<h2>Tips</h2><p>See <a href="https://example.com/a">this</a>'
            " and <strong>that</strong>.</p><ul><li>one</li></ul>"
        )
        category.save()

        assert category.translations.get(language_code="en").intro_text == (
            '<h2>Tips</h2><p>See <a href="https://example.com/a" '
            'rel="noopener noreferrer">this</a> and <strong>that</strong>.'
            "</p><ul><li>one</li></ul>"
        )

    def test_invisible_residue_is_normalised_away_on_save(self):
        category = BlogCategoryFactory(slug="residue")
        category.set_current_language("en")
        category.footer_text = '<p onclick="x()" data-id="7">Hello</p><h3></h3>'
        category.save()

        assert (
            category.translations.get(language_code="en").footer_text
            == "<p>Hello</p>"
        )

    def test_a_script_is_refused_and_nothing_is_stored(self):
        category = BlogCategoryFactory(slug="refused")
        category.set_current_language("en")
        category.intro_text = "<p>Hello</p><script>alert(1)</script>"

        # A savepoint: the refusal comes from a failed save inside the
        # test's own transaction.
        with self.assertRaises(ValidationError) as caught:
            with transaction.atomic():
                category.save()

        [error] = caught.exception.error_dict["intro_text"]
        assert error.code == "unsupported_markup"
        assert error.params == {"markup": "<script>"}
        stored = category.translations.get(language_code="en")
        assert stored.intro_text == ""


class BlogCategoryApiTextTestCase(TestURLFixerMixin, APITestCase):
    def setUp(self):
        self.category = _category()
        self.other = BlogCategoryFactory(slug="other")

    def test_the_detail_serves_every_new_field_in_each_language(self):
        response = self.client.get(
            reverse("blog-category-detail", args=[self.category.pk])
        )

        assert response.status_code == status.HTTP_200_OK
        translations = response.data["translations"]
        for language, values in (("el", EL), ("en", EN)):
            served = translations[language]
            assert {name: served[name] for name in values} == values

    def test_the_list_carries_only_the_name_and_description(self):
        response = self.client.get(reverse("blog-category-list"))

        assert response.status_code == status.HTTP_200_OK
        [row] = [
            r for r in response.data["results"] if r["id"] == self.category.pk
        ]
        for language in ("el", "en"):
            assert set(row["translations"][language]) == {
                "name",
                "description",
            }

    def test_the_detail_embeds_its_children_without_the_texts(self):
        child = BlogCategoryFactory(slug="child", parent=self.category)

        response = self.client.get(
            reverse("blog-category-detail", args=[self.category.pk])
        )

        [served] = response.data["children"]
        assert served["id"] == child.pk
        assert set(served["translations"]["en"]) == {"name", "description"}

    def test_a_post_embeds_its_category_without_the_texts(self):
        post = BlogPostFactory(category=self.category, is_published=True)

        response = self.client.get(reverse("blog-post-detail", args=[post.pk]))

        assert response.status_code == status.HTTP_200_OK
        served = response.data["category"]
        assert served["id"] == self.category.pk
        for language in ("el", "en"):
            assert set(served["translations"][language]) == {
                "name",
                "description",
            }

    def test_a_category_without_them_serves_empty_seo_and_empty_texts(self):
        response = self.client.get(
            reverse("blog-category-detail", args=[self.other.pk])
        )

        served = response.data["translations"]["en"]
        assert served["intro_text"] == ""
        assert served["footer_text"] == ""
        assert [served[name] for name in SEO_FIELDS] == ["", "", ""]


class BlogCategoryApiWriteTextTestCase(TestURLFixerMixin, APITestCase):
    def setUp(self):
        self.client.force_authenticate(
            user=UserAccountFactory(
                num_addresses=0, is_superuser=True, is_staff=True
            )
        )

    def test_a_category_is_created_with_them(self):
        response = self.client.post(
            reverse("blog-category-list"),
            {
                "slug": "security",
                "translations": {
                    "el": {name: EL[name] for name in EL},
                    "en": {name: EN[name] for name in EN},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        category = BlogCategory.objects.get(slug="security")
        assert _stored(category, "el") == EL
        assert _stored(category, "en") == EN

    def test_a_script_in_a_text_is_a_400_with_its_code(self):
        category = BlogCategoryFactory(slug="security")

        response = self.client.patch(
            reverse("blog-category-detail", args=[category.pk]),
            {"translations": {"en": {"footer_text": "<script>x()</script>"}}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        [error] = response.data["translations"]["en"]["footer_text"]
        assert error.code == "unsupported_markup"
        stored = category.translations.get(language_code="en")
        assert stored.footer_text == ""


class BlogCategoryAdminTextTestCase(TestURLFixerMixin, APITestCase):
    def setUp(self):
        fake = FakeCatalogue()
        clear_catalogue_cache()
        patcher = mock.patch(
            "builder.storefront.requests.get", side_effect=fake.get
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(clear_catalogue_cache)
        self.client = Client()
        self.client.force_login(
            UserAccountFactory(num_addresses=0, admin=True),
            backend="tenant.auth_backends.PlatformStaffBackend",
        )
        self.category = _category()
        self.url = reverse(
            "admin:blog_blogcategory_change", args=[self.category.pk]
        )

    def test_the_change_form_shows_the_new_fields(self):
        response = self.client.get(self.url, {"language": "el"})

        assert response.status_code == status.HTTP_200_OK
        form = response.context["adminform"].form
        assert [
            name
            for name in ("intro_text", "footer_text", *SEO_FIELDS)
            if name in form.fields
        ] == ["intro_text", "footer_text", *SEO_FIELDS]
        assert form.initial["seo_title"] == EL["seo_title"]
        assert form.initial["intro_text"] == EL["intro_text"]
        groups = [
            options["fields"]
            for _title, options in response.context[
                "adminform"
            ].model_admin.get_fieldsets(response.wsgi_request, self.category)
        ]
        assert ("intro_text", "footer_text") in groups
        assert SEO_FIELDS in groups

    def test_the_change_form_saves_them(self):
        response = self.client.post(
            f"{self.url}?language=en",
            {
                **shown_by(self.client, f"{self.url}?language=en"),
                "name": "Security",
                "description": "",
                "parent": "",
                "slug": self.category.slug,
                "sort_order": self.category.sort_order or 0,
                "icon": "",
                "intro_text": "<p>New intro</p>",
                "footer_text": "<p>New footer</p>",
                "seo_title": "New title",
                "seo_description": "New description",
                "seo_keywords": "new, words",
            },
        )

        assert response.status_code == status.HTTP_302_FOUND, (
            response.context["adminform"].form.errors
            if response.context
            else response.content
        )
        assert _stored(self.category, "en") == {
            "name": "Security",
            "intro_text": "<p>New intro</p>",
            "footer_text": "<p>New footer</p>",
            "seo_title": "New title",
            "seo_description": "New description",
            "seo_keywords": "new, words",
        }
        assert _stored(self.category, "el") == EL
