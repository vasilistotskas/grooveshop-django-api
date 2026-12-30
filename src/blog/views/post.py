from __future__ import annotations

from datetime import timedelta
from functools import cached_property
from importlib import import_module

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema_view,
)
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from blog.filters.comment import BlogCommentFilter
from blog.filters.post import BlogPostFilter
from blog.models.post import BlogPost
from blog.quiz import reward_quiz
from blog.serializers.comment import BlogCommentSerializer
from blog.serializers.like import BlogLikeResponseSerializer
from blog.serializers.post import (
    BlogPostDetailSerializer,
    BlogPostFeedQuerySerializer,
    BlogPostFeedSerializer,
    BlogPostLikedPostsRequestSerializer,
    BlogPostLikedPostsResponseSerializer,
    BlogPostSerializer,
    BlogPostWriteSerializer,
)
from blog.serializers.quiz import BlogQuizRewardSerializer
from blog.strategies.related_posts_strategy import RelatedPostsStrategy
from blog.strategies.weighted_related_posts_strategy import (
    WeightedRelatedPostsStrategy,
)
from blog.throttles import QuizCompleteThrottle
from blog.views.like import BlogLikeViewSet
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from core.api.throttling import ViewCountThrottle
from core.filters.camel_case_ordering import ActionOrdering
from core.utils.ids import parse_count
from core.utils.views import cache_methods
from tenant.features import feature_gates
from tenant.membership import is_store_staff
from tenant.permissions import IsBlogEnabled

#: How many days back ``trending`` looks when the request names none.
TRENDING_DEFAULT_DAYS = 7

serializers_config: SerializersConfig = {
    **crud_config(
        list=BlogPostSerializer,
        detail=BlogPostDetailSerializer,
        write=BlogPostWriteSerializer,
    ),
    "like": ActionConfig(
        response=BlogLikeResponseSerializer,
        operation_id="likeBlogPost",
        summary=_("Like a blog post"),
        description=_(
            "Adds the signed-in account's like to the post. "
            "If the post is already liked, the call succeeds "
            "and changes nothing."
        ),
        tags=["Blog Posts"],
    ),
    "unlike": ActionConfig(
        response=BlogLikeResponseSerializer,
        operation_id="unlikeBlogPost",
        summary=_("Unlike a blog post"),
        description=_(
            "Removes the signed-in account's like from the post. "
            "If the post is not liked, the call succeeds "
            "and changes nothing."
        ),
        tags=["Blog Posts"],
    ),
    "update_likes": ActionConfig(
        response=BlogPostDetailSerializer,
        operation_id="toggleBlogPostLike",
        summary=_("Toggle post like"),
        description=_("Like or unlike a blog post. Toggles the like status."),
        tags=["Blog Posts"],
    ),
    "complete_quiz": ActionConfig(
        response=BlogQuizRewardSerializer,
        operation_id="completeBlogPostQuiz",
        summary=_("Finish a post's quiz"),
        description=_(
            "Records that the signed-in customer finished the quiz of the "
            "post and gives the store's points for it, once per post. Takes "
            "no body. When no points are given, the answer says why."
        ),
        tags=["Blog Posts"],
    ),
    "update_view_count": ActionConfig(
        responses={204: None},
        operation_id="incrementBlogPostViews",
        summary=_("Increment post view count"),
        description=_("Increment the view count for a blog post."),
        tags=["Blog Posts"],
    ),
    "related_posts": ActionConfig(
        response=BlogPostSerializer,
        many=True,
        paginated=False,
        operation_id="listBlogPostRelated",
        summary=_("Get related posts"),
        description=_("Get related posts for a blog post."),
        tags=["Blog Posts"],
        parameters=[
            OpenApiParameter(
                name="id",
                description="A unique integer value identifying this blog post.",
                required=True,
                type=int,
                location=OpenApiParameter.PATH,
            ),
        ],
    ),
    "liked_posts": ActionConfig(
        request=BlogPostLikedPostsRequestSerializer,
        response=BlogPostLikedPostsResponseSerializer,
        operation_id="checkBlogPostLikes",
        summary=_("Get liked posts"),
        description=_("Get all posts that the authenticated user has liked."),
        tags=["Blog Posts"],
    ),
    "comments": ActionConfig(
        response=BlogCommentSerializer,
        many=True,
        operation_id="listBlogPostComments",
        summary=_("Get post comments"),
        description=_("Get all comments for a blog post."),
        tags=["Blog Posts"],
        parameters=[
            OpenApiParameter(
                name="parent",
                type=str,
                description="Parent comment ID",
                required=False,
            ),
            OpenApiParameter(
                name="parent__isnull",
                type=bool,
                description="Filter comments with no parent",
                required=False,
            ),
        ],
    ),
    "trending": ActionConfig(
        response=BlogPostSerializer,
        many=True,
        operation_id="listTrendingBlogPosts",
        summary=_("Get trending posts"),
        description=_(
            "Get trending blog posts based on recent engagement metrics. "
            "Combines views, likes, and comments from recent time period."
        ),
        tags=["Blog Posts"],
        parameters=[
            OpenApiParameter(
                name="days",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Number of days to look back for trending calculation",
                required=False,
                default=TRENDING_DEFAULT_DAYS,
            ),
        ],
    ),
    "popular": ActionConfig(
        response=BlogPostSerializer,
        many=True,
        operation_id="listPopularBlogPosts",
        summary=_("Get popular posts"),
        description=_(
            "Get most popular blog posts based on all-time engagement metrics."
        ),
        tags=["Blog Posts"],
    ),
    "feed": ActionConfig(
        response=BlogPostFeedSerializer,
        many=True,
        paginated=False,
        operation_id="listBlogPostFeed",
        summary=_("Get the posts for the RSS feed"),
        description=_(
            "The newest published posts with their full body, in one "
            "response, for the storefront's RSS feed."
        ),
        tags=["Blog Posts"],
        parameters=[BlogPostFeedQuerySerializer],
    ),
    "featured": ActionConfig(
        response=BlogPostSerializer,
        many=True,
        operation_id="listFeaturedBlogPosts",
        summary=_("Get featured posts"),
        description=_(
            "Get posts marked as featured, ordered by publication date."
        ),
        tags=["Blog Posts"],
    ),
}


# The actions whose response is a list of posts in the list shape.
LIST_SHAPED_ACTIONS = frozenset(
    {"list", "trending", "popular", "featured", "related_posts"}
)

# The sort contract of a list of posts. Shared with the author and
# category ``posts`` actions, which paginate BlogPost rows from another
# viewset and therefore cannot inherit that viewset's ``ordering_fields``.
BLOG_POST_ORDERING = ActionOrdering(
    fields=(
        "id",
        "created_at",
        "updated_at",
        "published_at",
        "view_count",
        "featured",
    ),
    default=("-created_at",),
)


@extend_schema_view(
    **create_schema_view_config(
        model_class=BlogPost,
        display_config={
            "tag": "Blog Post",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
@cache_methods(settings.DEFAULT_CACHE_TTL, methods=["list", "retrieve", "feed"])
class BlogPostViewSet(BlogLikeViewSet):
    staff_actions = frozenset(
        {
            "list",
            "retrieve",
            "comments",
            "related_posts",
            "trending",
            "popular",
            "feed",
            "featured",
        }
    )
    queryset = BlogPost.objects.all()
    serializers_config = serializers_config

    ordering_fields = list(BLOG_POST_ORDERING.fields)
    ordering = list(BLOG_POST_ORDERING.default)

    def get_object_for_update(self):
        # A save of the post, a like's too, places it in its series.
        try:
            BlogPost.lock_series_of(self.kwargs["pk"])
        except ValueError:
            pass  # a malformed key: ``get_object`` answers 404
        return super().get_object_for_update()

    def like_changed(self, target) -> None:
        # The save moves updated_at, reindexes the post's translations and
        # invalidates the blog cache, as the toggle does.
        target.save()

    def get_permissions(self):
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
        ):
            return [IsBlogEnabled(), StoreStaffModelPermissions()]
        if self.action in ("liked_posts", "like", "unlike", "complete_quiz"):
            # Enforced by the permission layer, which runs BEFORE the
            # handler. The equivalent check used to sit inside the
            # action, AFTER request-body validation, so an anonymous
            # caller who sent no or malformed `postIds` was told 400 and
            # never learned the call needed authentication at all.
            return [IsBlogEnabled(), IsAuthenticated()]
        if self.action == "comments":
            # A post's comments are the comments feature: with it off
            # they are gone here too, as on /blog/comment.
            return [
                *(gate() for gate in feature_gates("blog_comments")),
                AllowAny(),
            ]
        return [IsBlogEnabled(), AllowAny()]

    # What a reader sees as it is stored. The body is rich-text HTML, so
    # an ``icontains`` over it matched markup (``div``, ``href``, an
    # image's file name); shoppers' body search is Meilisearch, which
    # indexes the body's visible text (``BlogPostTranslation.MeiliMeta``).
    search_fields = [
        "translations__title",
        "translations__subtitle",
        "category__translations__name",
        "tags__translations__name",
    ]

    def get_queryset(self):
        """
        Return optimized queryset based on action.

        Uses BlogPost.objects.for_list() for the actions that answer with
        the list serializer. Detail responses prefetch likers. The feed
        has its own projection, and likes and views need no prefetch.
        """
        if self.action in LIST_SHAPED_ACTIONS:
            queryset = BlogPost.objects.for_list()
        elif self.action == "feed":
            queryset = BlogPost.objects.for_feed()
        elif self.action in (
            "like",
            "unlike",
            "update_view_count",
            "complete_quiz",
        ):
            queryset = BlogPost.objects.all()
        else:
            queryset = BlogPost.objects.for_detail()

        # Drafts (unpublished posts) must never be exposed to the public;
        # only staff may see them (e.g. admin preview). The read actions are
        # AllowAny, so without this filter anonymous callers can enumerate
        # unpublished posts by id.
        return queryset.visible_to(self.request.user)

    def get_filterset_class(self):
        if self.action == "comments":
            return None
        return BlogPostFilter

    @property
    def filterset_class(self):
        return self.get_filterset_class()

    @cached_property
    def related_posts_strategy(self):
        strategies_with_weights: list[tuple[RelatedPostsStrategy, float]] = []
        for strategy_config in settings.RELATED_POSTS_STRATEGIES:
            strategy_path = strategy_config["strategy"]
            weight = strategy_config["weight"]
            module_path, class_name = strategy_path.rsplit(".", 1)
            module = import_module(module_path)
            strategy_class = getattr(module, class_name)
            strategy_instance = strategy_class()
            strategies_with_weights.append((strategy_instance, weight))

        limit = getattr(settings, "RELATED_POSTS_LIMIT", 8)
        return WeightedRelatedPostsStrategy(
            strategies_with_weights, limit=limit
        )

    def get_related_posts_strategy(self):
        return self.related_posts_strategy

    @action(detail=True, methods=["POST"])
    @transaction.atomic
    def update_likes(self, request, pk=None):
        if not request.user.is_authenticated:
            return Response(
                {
                    "detail": _(
                        "Authentication credentials were not provided."
                    ),
                    "code": "authentication_required",
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Locked like ``like`` and ``unlike``, so a toggle and a like of the
        # same post cannot both change it.
        post = self.get_object_for_update()
        user = request.user

        if post.likes.filter(pk=user.pk).exists():
            post.likes.remove(user)
        else:
            post.likes.add(user)
        post.save()

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            post, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["POST"],
        throttle_classes=[ViewCountThrottle],
    )
    def update_view_count(self, request, pk=None):
        # One atomic UPDATE through the visibility-scoped queryset: a post
        # this caller may not see counts nothing and is a 404, as on the
        # detail route. Nothing is loaded or sent back; no caller reads it.
        counted = (
            self.get_queryset()
            .filter(pk=pk)
            .update(view_count=F("view_count") + 1)
        )
        if not counted:
            raise NotFound
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(
        detail=True,
        methods=["POST"],
        throttle_classes=[QuizCompleteThrottle],
    )
    def complete_quiz(self, request, pk=None):
        post = self.get_object()
        if not post.quiz_questions.exists():
            raise NotFound(_("This post has no quiz."), code="quiz_not_found")
        response_serializer_class = self.get_response_serializer()
        return Response(
            response_serializer_class(reward_quiz(post, request.user)).data
        )

    @action(detail=True, methods=["GET"], pagination_class=None)
    def related_posts(self, request, pk=None):
        post = self.get_object()
        strategy = self.get_related_posts_strategy()
        related_posts = strategy.get_related_posts(post)

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            related_posts, many=True, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["POST"])
    def liked_posts(self, request, *args, **kwargs):
        # Authentication is a permission-class concern (see
        # get_permissions): `likes=user` casts the user to its pk, so an
        # AnonymousUser raised `TypeError: Field 'id' expected a number`
        # - a 500 on what was an AllowAny action.
        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        user = request.user
        post_ids = request_serializer.validated_data["post_ids"]

        liked_post_ids = BlogPost.objects.filter(
            likes=user, id__in=post_ids
        ).values_list("id", flat=True)

        response_data = {"post_ids": list(liked_post_ids)}

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(response_data)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["GET"])
    def comments(self, request, pk=None):
        post = self.get_object()

        self.search_fields = []

        queryset = post.comments.select_related(
            "user__reading_streak", "parent"
        ).prefetch_related("translations", "likes")

        if not is_store_staff(request.user):
            queryset = queryset.reachable()

        comment_filterset = BlogCommentFilter(
            data=request.GET, queryset=queryset, request=request
        )

        if comment_filterset.is_valid():
            queryset = comment_filterset.qs
        else:
            return Response(
                {
                    "filter_errors": comment_filterset.errors,
                    "code": "invalid_filter",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @staticmethod
    def _trending_cutoff(request):
        """How far back trending looks: ``days`` (a whole number of days, 7
        when left out), as the date it reaches. A value that is no such number,
        or lies past ``MAX_WINDOW_DAYS``, is a 400 rather than a 500."""
        raw = request.query_params.get("days")
        days = TRENDING_DEFAULT_DAYS if raw is None else parse_count(raw)
        if days is not None and days <= settings.MAX_WINDOW_DAYS:
            return timezone.now() - timedelta(days=days)
        raise ValidationError(
            {"days": _("Must be a whole number of days.")},
            code="invalid_days",
        )

    @action(detail=False, methods=["GET"])
    def trending(self, request):
        cutoff_date = self._trending_cutoff(request)

        queryset = (
            self.get_queryset()
            .filter(published_at__gte=cutoff_date)
            .with_likes_count()
            .with_comments_count(approved_only=True)
            .annotate(
                trending_score=F("view_count")
                + (F("likes_count") * 2)
                + (F("comments_count") * 3),
            )
            .order_by("-trending_score")
        )

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=False, methods=["GET"])
    def popular(self, request):
        queryset = (
            self.get_queryset()
            .with_likes_count()
            .order_by("-likes_count", "-view_count")
        )

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    # ``filter_backends=[]``: the feed takes ``count`` only and runs no
    # filter, search or ordering, so the schema must not advertise them.
    @action(
        detail=False, methods=["GET"], pagination_class=None, filter_backends=[]
    )
    def feed(self, request):
        query = BlogPostFeedQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        queryset = self.get_queryset().published()
        queryset = queryset.order_by(
            F("published_at").desc(nulls_last=True), "-id"
        )[: query.validated_data["count"]]

        response_serializer_class = self.get_response_serializer()
        return Response(
            response_serializer_class(
                queryset, many=True, context=self.get_serializer_context()
            ).data
        )

    @action(detail=False, methods=["GET"])
    def featured(self, request):
        queryset = (
            self.get_queryset().filter(featured=True).order_by("-published_at")
        )

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )
