from __future__ import annotations

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_view
from rest_framework import permissions, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from blog.filters.comment import BlogCommentFilter
from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from blog.serializers.comment import (
    BlogCommentDetailSerializer,
    BlogCommentLikedCommentsRequestSerializer,
    BlogCommentLikedCommentsResponseSerializer,
    BlogCommentSerializer,
    BlogCommentWriteSerializer,
)
from blog.serializers.like import BlogLikeResponseSerializer
from blog.serializers.post import (
    BlogPostDetailSerializer,
)
from blog.views.like import BlogLikeViewSet
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import IsOwnerOrAdmin
from core.api.serializers import ErrorResponseSerializer
from tenant.features import feature_gates
from tenant.membership import is_store_staff

#: The actions on one comment that its author may run while it waits for
#: approval.
OWN_WAITING_ACTIONS = frozenset(
    {"retrieve", "update", "partial_update", "destroy"}
)

serializers_config: SerializersConfig = {
    **crud_config(
        list=BlogCommentSerializer,
        detail=BlogCommentDetailSerializer,
        write=BlogCommentWriteSerializer,
    ),
    "replies": ActionConfig(
        response=BlogCommentSerializer,
        many=True,
        operation_id="listBlogCommentReplies",
        summary=_("Get comment replies"),
        description=_(
            "Get all replies (children) of this comment in threaded structure."
        ),
        tags=["Blog Comments"],
    ),
    "thread": ActionConfig(
        response=BlogCommentSerializer,
        many=True,
        operation_id="getBlogCommentThread",
        summary=_("Get comment thread"),
        description=_(
            "Get the complete thread (all ancestors and descendants) of this comment."
        ),
        tags=["Blog Comments"],
    ),
    "like": ActionConfig(
        response=BlogLikeResponseSerializer,
        operation_id="likeBlogComment",
        summary=_("Like a comment"),
        description=_(
            "Adds the signed-in account's like to the comment. "
            "If the comment is already liked, the call succeeds "
            "and changes nothing."
        ),
        tags=["Blog Comments"],
    ),
    "unlike": ActionConfig(
        response=BlogLikeResponseSerializer,
        operation_id="unlikeBlogComment",
        summary=_("Unlike a comment"),
        description=_(
            "Removes the signed-in account's like from the comment. "
            "If the comment is not liked, the call succeeds "
            "and changes nothing."
        ),
        tags=["Blog Comments"],
    ),
    "update_likes": ActionConfig(
        response=BlogCommentDetailSerializer,
        operation_id="toggleBlogCommentLike",
        summary=_("Toggle comment like"),
        description=_("Like or unlike a comment. Toggles the like status."),
        tags=["Blog Comments"],
    ),
    "comment_post": ActionConfig(
        response=BlogPostDetailSerializer,
        operation_id="getBlogCommentPost",
        summary=_("Get comment's blog post"),
        description=_("Get the blog post that this comment belongs to."),
        tags=["Blog Comments"],
    ),
    "liked_comments": ActionConfig(
        request=BlogCommentLikedCommentsRequestSerializer,
        response=BlogCommentLikedCommentsResponseSerializer,
        operation_id="checkBlogCommentLikes",
        summary=_("Check bulk like status"),
        description=_(
            "Check which comments from a list are liked by the current user."
        ),
        tags=["Blog Comments"],
    ),
    "my_comments": ActionConfig(
        response=BlogCommentSerializer,
        many=True,
        operation_id="listMyBlogComments",
        summary=_("Get current user's comments"),
        description=_(
            "Get all comments made by the currently authenticated user."
        ),
        tags=["Blog Comments"],
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=BlogComment,
        display_config={
            "tag": "Blog Comments",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
class BlogCommentViewSet(BlogLikeViewSet):
    staff_actions = frozenset(
        {
            "list",
            "retrieve",
            "update",
            "partial_update",
            "destroy",
            "replies",
            "thread",
            "comment_post",
        }
    )
    queryset = BlogComment.objects.all()
    serializers_config = serializers_config

    filterset_class = BlogCommentFilter
    ordering_fields = [
        "id",
        "created_at",
        "updated_at",
        "level",
        "lft",
        "approved",
        # Annotated by ``BlogCommentQuerySet.with_engagement``.
        "likes_count",
        "replies_count",
    ]
    ordering = ["-created_at"]
    search_fields = [
        "translations__content",
        "post__translations__title",
    ]

    def get_queryset(self):
        if self.action == "list":
            queryset = BlogComment.objects.for_list()
        elif self.action in ("like", "unlike"):
            queryset = BlogComment.objects.all()
        else:
            queryset = BlogComment.objects.for_detail()

        user = self.request.user
        if not is_store_staff(user):
            shown = Q(approved=True)
            # Its author opens, edits and deletes a comment that waits, by
            # its own address. Lists, replies, threads and counts show
            # approved comments only, the author's too.
            if user.is_authenticated and self.action in OWN_WAITING_ACTIONS:
                shown |= Q(user=user)
            queryset = queryset.filter(shown)
            if self.action == "list":
                queryset = queryset.reachable()
            # A comment on a post the caller cannot see must not be
            # reachable either. Gating here rather than in each
            # serializer closes three doors at once: the `comment_post` action
            # (`get_object()` now 404s), `BlogCommentDetailSerializer.
            # get_post` (only reachable through a visible comment), and
            # the `?post__isPublished=false` filter, which was the
            # enumeration handle.
            #
            # Verified before: `GET /blog/post/<draft>` answered 404
            # while `GET /blog/comment/<pk>/post` answered 200 with 6541
            # characters of the same draft's body.
            queryset = queryset.filter(
                post__in=BlogPost.objects.visible_to(self.request.user)
            )

        return queryset.annotate(
            has_replies=Exists(
                BlogComment.objects.filter(parent=OuterRef("pk"), approved=True)
            )
        )

    def get_permissions(self):
        # Feature gates always fire first (raise 404 when disabled): the
        # blog plan flag, then the store's switches comments need.
        base: list[permissions.BasePermission] = [
            gate() for gate in feature_gates("blog_comments")
        ]
        if self.action in [
            "create",
            "update",
            "partial_update",
            "destroy",
            "liked_comments",
            "my_comments",
        ]:
            base.append(IsOwnerOrAdmin())
        elif self.action in ("update_likes", "like", "unlike"):
            # Liking is meant for OTHER users' comments, so it must not
            # require comment ownership — any authenticated user may like,
            # unlike or toggle a like on any comment (IsOwnerOrAdmin here
            # made likes owner-only, i.e. nobody could like another user's
            # comment).
            base.append(IsAuthenticated())
        return base

    def perform_destroy(self, instance):
        # Deleting a comment takes its replies with it (``parent`` is
        # CASCADE). While it waits, its author may not delete other
        # people's replies that way; store staff may.
        user = self.request.user
        if (
            not instance.approved
            and not is_store_staff(user)
            and instance.get_descendants().exclude(user=user).exists()
        ):
            raise PermissionDenied(
                _(
                    "Others have replied to this comment, so it cannot be "
                    "deleted while it waits for approval."
                ),
                code="comment_has_replies",
            )
        super().perform_destroy(instance)

    def _visible_relatives(self, queryset):
        """Narrow a tree queryset the way ``get_queryset`` narrows the root.

        MPTT walks the tree by ``tree_id``/``lft``, not by post, and
        nothing in the database ties a reply to its parent's post — so
        these relatives are NOT guaranteed to share the root's post and
        must be gated on their own. That is reachable, not theoretical:
        the write serializer's same-post check used to be skipped
        whenever a PATCH omitted ``post``, so a caller could point their
        own public comment's ``parent`` at a comment on someone's draft
        and then read it back through ``thread``'s ancestors — verified,
        200 with the hidden comment's content, while a direct GET on it
        answered 404.
        """
        queryset = queryset.select_related("user__reading_streak", "post")
        if is_store_staff(self.request.user):
            return queryset
        return queryset.reachable().filter(
            post__in=BlogPost.objects.visible_to(self.request.user)
        )

    @action(detail=True, methods=["GET"])
    def replies(self, request, pk=None):
        comment = self.get_object()
        queryset = (
            self._visible_relatives(comment.get_children())
            .prefetch_related("likes")
            .order_by("created_at")
        )

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["GET"])
    def thread(self, request, pk=None):
        comment = self.get_object()

        ancestors = self._visible_relatives(comment.get_ancestors())
        descendants = self._visible_relatives(comment.get_descendants())

        queryset = [*list(ancestors), comment, *list(descendants)]
        queryset = sorted(queryset, key=lambda x: x.created_at)

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["POST"])
    @transaction.atomic
    def update_likes(self, request, pk=None):
        # Locked like ``like`` and ``unlike``, so a toggle and a like of the
        # same comment cannot both add it and notify its owner twice.
        comment = self.get_object_for_update()
        user = request.user

        if comment.likes.filter(id=user.id).exists():
            comment.likes.remove(user)
            liked = False
        else:
            comment.likes.add(user)
            liked = True

        comment.refresh_from_db()

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            comment, context=self.get_serializer_context()
        )
        data = response_serializer.data.copy()
        data["action"] = "liked" if liked else "unliked"

        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["GET"])
    def comment_post(self, request, pk=None):
        self.ordering_fields = []
        self.ordering = []
        self.search_fields = []

        comment = self.get_object()
        post = comment.post

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            post, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    @action(detail=False, methods=["POST"])
    def liked_comments(self, request, *args, **kwargs):
        request_serializer_class = self.get_request_serializer()
        serializer = request_serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        comment_ids = serializer.validated_data["comment_ids"]
        user = request.user

        queryset = BlogComment.objects.filter(id__in=comment_ids, likes=user)
        if not is_store_staff(self.request.user):
            queryset = queryset.filter(approved=True)

        liked_ids = list(queryset.values_list("id", flat=True))

        response_data = {"liked_comment_ids": liked_ids}

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(response_data)
        return Response(response_serializer.data)

    @action(detail=False, methods=["GET"])
    def my_comments(self, request):
        queryset = (
            BlogComment.objects.select_related(
                "user__reading_streak",
                "post",
                "parent",
                "post__category",
                "post__author",
            )
            .prefetch_related(
                "likes",
                "translations",
                "children",
                "post__translations",
            )
            .annotate(
                likes_count_field=Count("likes", distinct=True),
                has_replies=Exists(
                    BlogComment.objects.filter(
                        parent=OuterRef("pk"), approved=True
                    )
                ),
            )
            .filter(user=request.user)
            .order_by("-created_at")
        )

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )
