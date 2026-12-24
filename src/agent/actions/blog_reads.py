"""The blog's categories and tags, which a post takes by id."""

from __future__ import annotations

from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from agent.actions.names import translated
from agent.actions.paging import PageInputSerializer, page, paged
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_BLOG_READ
from blog.models.category import BlogCategory
from blog.models.tag import BlogTag


class BlogCategoryRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    parent_id = serializers.IntegerField(allow_null=True)
    translations = translated(BlogCategory, ("name",))


class BlogTagRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    translations = translated(BlogTag, ("name",))


def list_blog_categories(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    rows = BlogCategory.objects.prefetch_related("translations").order_by(
        "tree_id", "lft"
    )
    return page(rows, data)


def list_blog_tags(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    rows = (
        BlogTag.objects.filter(active=True)
        .prefetch_related("translations")
        .order_by("sort_order", "id")
    )
    return page(rows, data)


LIST_BLOG_CATEGORIES = Action(
    name="list_blog_categories",
    title=_("List blog categories"),
    description=_(
        "Lists the blog's categories as a tree (each with its parent's id), "
        "with their names per language. A post takes a category by its id."
    ),
    scope=SCOPE_STAFF_BLOG_READ,
    permission="blog.view_blogcategory",
    tier=Tier.A,
    input_serializer=PageInputSerializer,
    output_serializer=paged(BlogCategoryRowSerializer),
    run=list_blog_categories,
    features=("blog",),
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

LIST_BLOG_TAGS = Action(
    name="list_blog_tags",
    title=_("List blog tags"),
    description=_(
        "Lists the blog's active tags with their names per language. A post "
        "takes tags by their ids."
    ),
    scope=SCOPE_STAFF_BLOG_READ,
    permission="blog.view_blogtag",
    tier=Tier.A,
    input_serializer=PageInputSerializer,
    output_serializer=paged(BlogTagRowSerializer),
    run=list_blog_tags,
    features=("blog",),
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

ACTIONS: tuple[Action, ...] = (LIST_BLOG_CATEGORIES, LIST_BLOG_TAGS)
