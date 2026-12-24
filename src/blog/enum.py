from django.db import models
from django.utils.translation import pgettext_lazy


class BlogPostLevel(models.IntegerChoices):
    """How hard a post is to follow. The storefront writes its own words
    for each number, so these are the admin's."""

    EASY = 1, pgettext_lazy("blog post level", "Easy")
    MEDIUM = 2, pgettext_lazy("blog post level", "Medium")
    ADVANCED = 3, pgettext_lazy("blog post level", "Advanced")


class BlogQuizReason(models.TextChoices):
    """Why finishing a quiz paid nothing. The storefront writes its own words
    for each."""

    ALREADY_COMPLETED = "already_completed", "already_completed"
    LOYALTY_OFF = "loyalty_off", "loyalty_off"
    NO_POINTS = "no_points", "no_points"
    UNVERIFIED_EMAIL = "unverified_email", "unverified_email"
    DAILY_LIMIT = "daily_limit", "daily_limit"
