import pytest
from django.conf import settings
from django.test import TestCase

from blog.factories.post import BlogPostFactory
from blog.factories.tag import BlogTagFactory

languages = [
    lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
]
default_language = settings.PARLER_DEFAULT_LANGUAGE_CODE

pytestmark = pytest.mark.assert_english


class BlogTagModelTestCase(TestCase):
    def setUp(self):
        self.tag = BlogTagFactory(active=True)
        self.tag.sort_order = 0

    def test_fields(self):
        self.assertTrue(self.tag.active)

    def test_str_representation(self):
        tag_name = (
            self.tag.safe_translation_getter("name", any_language=True)
            or "Unnamed tag"
        )
        self.assertEqual(
            str(self.tag),
            f"{tag_name} ({'active' if self.tag.active else 'inactive'})",
        )

    def test_get_tag_posts_count(self):
        post = BlogPostFactory(
            num_tags=0,
            num_comments=0,
        )
        post.tags.set([self.tag])
        self.assertEqual(self.tag.get_posts_count, 1)
