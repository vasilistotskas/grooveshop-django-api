"""The blog reads behind ``/mcp/admin``: ``/api/v1/agent/staff/blog/*``.

What an AI app needs to find a draft it may change with the blog actions
(``agent.actions.blog``): a list of posts with their state, and one post
with its texts. Needs ``admin:blog:read`` on the token, ``blog.view_blogpost``
on the person's role and the store's blog plan.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from agent.enum import PostState
from agent.staff import SCOPE_STAFF_BLOG_READ
from agent.staff_auth import HasStaffScope
from agent.staff_views import (
    _LIMIT_PARAM,
    _SEARCH_PARAM,
    _TAGS,
    _UNAUTHORIZED,
    StaffAgentAPIView,
    _limit,
    _search,
)
from blog.models.post import BlogPost
from blog.serializers.post import TranslatedFieldsFieldExtend
from core.api.serializers import ErrorResponseSerializer
from tenant.permissions import IsBlogEnabled, IsStaffAiAccessEnabled


class StaffBlogPostSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    slug = serializers.CharField()
    title = serializers.CharField(
        help_text="In the store's default language, else any."
    )
    state = serializers.ChoiceField(
        choices=PostState.choices,
        help_text="Where the post stands for shoppers.",
    )
    category = serializers.IntegerField(allow_null=True)
    updated_at = serializers.DateTimeField()
    published_at = serializers.DateTimeField(allow_null=True)


class StaffBlogPostDetailSerializer(StaffBlogPostSerializer):
    tags = serializers.ListField(child=serializers.IntegerField())
    translations = TranslatedFieldsFieldExtend(shared_model=BlogPost)
    main_image_path = serializers.CharField()


def _state(post: BlogPost) -> str:
    if not post.is_published:
        return PostState.DRAFT
    if post.published_at is not None and post.published_at > timezone.now():
        return PostState.SCHEDULED
    return PostState.PUBLISHED


def _row(post: BlogPost) -> dict[str, Any]:
    return {
        "id": post.pk,
        "slug": post.slug,
        "title": post.safe_translation_getter("title", any_language=True) or "",
        "state": _state(post),
        "category": post.category_id,
        "updated_at": post.updated_at,
        "published_at": post.published_at,
    }


class _BlogReadView(StaffAgentAPIView):
    staff_scope = SCOPE_STAFF_BLOG_READ
    permission_classes = [IsStaffAiAccessEnabled, IsBlogEnabled, HasStaffScope]


class StaffAgentBlogPostsView(_BlogReadView):
    @extend_schema(
        operation_id="listAgentStaffBlogPosts",
        parameters=[
            OpenApiParameter(
                name="state",
                enum=[
                    PostState.DRAFT,
                    PostState.SCHEDULED,
                    PostState.PUBLISHED,
                ],
                type=OpenApiTypes.STR,
                description="Only posts in this state.",
            ),
            _SEARCH_PARAM,
            _LIMIT_PARAM,
        ],
        responses={
            200: StaffBlogPostSerializer(many=True),
            **_UNAUTHORIZED,
        },
        summary="Blog posts, newest first (store-admin agent surface)",
        description="Requires `admin:blog:read`.",
        tags=_TAGS,
    )
    def get(self, request: Request) -> Response:
        posts = BlogPost.objects.prefetch_related("translations")
        state = request.query_params.get("state")
        if state:
            if state == PostState.DRAFT:
                posts = posts.filter(is_published=False)
            elif state == PostState.SCHEDULED:
                posts = posts.scheduled()
            elif state == PostState.PUBLISHED:
                posts = posts.published()
            else:
                raise ValidationError(
                    {"state": "Unknown state."}, code="invalid_state"
                )
        search = _search(request)
        if search:
            posts = posts.filter(
                Q(translations__title__icontains=search)
                | Q(slug__icontains=search)
            ).distinct()
        rows = [
            _row(post)
            for post in posts.order_by("-updated_at", "-id")[: _limit(request)]
        ]
        return Response(StaffBlogPostSerializer(rows, many=True).data)


class StaffAgentBlogPostView(_BlogReadView):
    @extend_schema(
        operation_id="getAgentStaffBlogPost",
        responses={
            200: StaffBlogPostDetailSerializer,
            404: ErrorResponseSerializer,
            **_UNAUTHORIZED,
        },
        summary="One blog post with its texts (store-admin agent surface)",
        description="Requires `admin:blog:read`.",
        tags=_TAGS,
    )
    def get(self, request: Request, pk: int) -> Response:
        post = get_object_or_404(
            BlogPost.objects.prefetch_related("translations", "tags"), pk=pk
        )
        return Response(
            StaffBlogPostDetailSerializer(
                {
                    **_row(post),
                    "tags": [tag.pk for tag in post.tags.all()],
                    "translations": post.translations,
                    "main_image_path": post.main_image_path,
                }
            ).data
        )
