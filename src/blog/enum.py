from django.db import models
from django.utils.translation import pgettext_lazy


class BlogPostLevel(models.IntegerChoices):
    """How hard a post is to follow. The storefront writes its own words
    for each number, so these are the admin's."""

    EASY = 1, pgettext_lazy("blog post level", "Easy")
    MEDIUM = 2, pgettext_lazy("blog post level", "Medium")
    ADVANCED = 3, pgettext_lazy("blog post level", "Advanced")
