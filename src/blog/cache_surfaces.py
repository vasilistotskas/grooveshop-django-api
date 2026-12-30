"""The blog app's cache surfaces, which
``core.cache.surfaces.register_default_surfaces`` registers at boot."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from blog import page_purge
from core.cache.registry import CacheSurface
from core.cache.surfaces import (
    ACCOUNT_BOOKKEEPING_FIELDS,
    nuxt_functions,
    nuxt_handlers_matching,
    nuxt_page,
    nuxt_routes,
)

DJANGO_ANSWERS = (
    "*BlogPostViewSet_*",
    "*BlogCategoryViewSet_*",
    "*BlogTagViewSet_*",
    "*BlogAuthorViewSet_*",
)

# ``cache:nitro:handlers:Blog*`` prefix-matches every Nuxt
# blog handler (BlogPostViewSet, BlogPostDetailViewSet,
# BlogPostComments, BlogCategoryViewSet, BlogCategoryDetail,
# BlogCategoryPostsViewSet, BlogTagViewSet, BlogTagDetail,
# BlogAuthorViewSet, BlogAuthorDetail, BlogCommentViewSet).
# ``nuxt_handlers_matching("Blog")``, not ``nuxt_handlers("Blog")``: the
# latter matched zero keys (see the helper docstrings).
STOREFRONT_ANSWERS = nuxt_handlers_matching("Blog") + nuxt_functions(
    "builderDataBlogPost",
    "builderDataBlogCategory",
    "builderDataSlug",
)

SURFACES = (
    CacheSurface(
        code=page_purge.QUEUE.surface,
        label=_("Blog posts that changed"),
        description=_(
            "The lists of posts, and the pages of the posts that show a post"
            " that changed. Purges itself when a post, its quiz or a comment"
            " is saved. Purged by hand it clears the lists alone: to clear"
            " the pages of the posts too, purge Blog."
        ),
        django_patterns=DJANGO_ANSWERS,
        # Every page that lists posts; the posts' own pages are named one by
        # one (``blog.page_purge``).
        nuxt_patterns=STOREFRONT_ANSWERS
        + nuxt_page("/blog")
        + nuxt_routes("/blog/category", "/blog/categories", "/blog/author"),
        pages=page_purge.QUEUE,
        icon="article",
        group="content",
    ),
    CacheSurface(
        code="blog",
        label=_("Blog"),
        description=_(
            "Blog post list/detail, related posts, comments,"
            " categories, tags, and authors."
        ),
        django_patterns=DJANGO_ANSWERS,
        # ``nuxt_routes("/blog")`` adds the rendered pages —
        # /blog, /blog/categories, /blog/category/**, /blog/post/**
        # are SWR-cached (600s).
        nuxt_patterns=STOREFRONT_ANSWERS + nuxt_routes("/blog"),
        # A save of a post, its quiz or its comments purges only the pages
        # that show the post (``blog.page_purge``); their other writes, and
        # every write to the rest, purge the whole blog.
        invalidated_by=(
            "blog.BlogPost",
            "blog.BlogPostTranslation",
            # A part's page names its series and its neighbours.
            "blog.BlogSeries",
            "blog.BlogSeriesTranslation",
            "blog.BlogQuizQuestion",
            "blog.BlogQuizQuestionTranslation",
            "blog.BlogCategory",
            "blog.BlogCategoryTranslation",
            "blog.BlogAuthor",
            "blog.BlogAuthorTranslation",
            "blog.BlogTag",
            "blog.BlogTagTranslation",
            # Its details arrive after the post's own save
            # (``videos.youtube``), and change on a daily refresh.
            "videos.YouTubeVideo",
            # Approving or hiding a comment is a moderator edit.
            "blog.BlogComment",
            "blog.BlogCommentTranslation",
            # An author's and a commenter's public identity: name and
            # avatar with its size (``UserPublicSerializer``).
            "user.UserAccount",
        ),
        # A sign-in or a loyalty update changes no public identity.
        ignored_update_fields=ACCOUNT_BOOKKEEPING_FIELDS,
        icon="article",
        group="content",
    ),
)
