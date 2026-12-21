import copy

from django.conf import settings
from django.test import TestCase, override_settings

from blog.models.category import BlogCategory
from core.api.schema import generate_schema_multi_lang

# Every translated field of a blog category, in the model's order.
CATEGORY_FIELDS = (
    "name",
    "description",
    "intro_text",
    "footer_text",
    "seo_title",
    "seo_description",
    "seo_keywords",
)


class GenerateSchemaMultiLangTest(TestCase):
    def _get_languages(self):
        return [
            lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
        ]

    def test_generate_schema_empty(self):
        instance = BlogCategory()

        schema = generate_schema_multi_lang(instance)

        expected_schema = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

        for lang in self._get_languages():
            expected_schema["properties"][lang] = {
                "type": "object",
                "properties": {
                    name: {"type": "string"} for name in CATEGORY_FIELDS
                },
            }

        self.assertEqual(schema, expected_schema)

    def test_generate_schema_with_translations(self):
        instance = BlogCategory()
        instance.name = "name"
        instance.save()

        schema = generate_schema_multi_lang(instance)

        expected_schema = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

        for lang in self._get_languages():
            expected_schema["properties"][lang] = {
                "type": "object",
                "properties": {
                    name: {"type": "string"} for name in CATEGORY_FIELDS
                },
            }

        self.assertEqual(schema, expected_schema)

    def test_generate_schema_no_languages(self):
        patched = copy.deepcopy(settings.PARLER_LANGUAGES)
        patched[settings.SITE_ID] = []

        with override_settings(PARLER_LANGUAGES=patched):
            instance = BlogCategory()
            instance.name = "name"
            instance.save()

            schema = generate_schema_multi_lang(instance)

            expected_schema = {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            }

            self.assertEqual(schema, expected_schema)
