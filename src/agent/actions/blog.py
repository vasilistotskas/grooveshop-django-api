"""The blog actions: an AI app finds posts, writes one as a draft, edits a
draft, and proposes a change to a published post.

``list_posts`` and ``get_post`` are reads (``Action.read_only``): they find
data under ``admin:blog:read`` and change nothing.

``create_post`` and ``update_draft_post`` are tier A: a draft is invisible
to shoppers (search indexes only live posts, ``BlogPostTranslation.meili_filter``,
and every public read hides it, ``BlogPost.objects.visible_to``), and a
person publishes it in the admin. Publishing is never an action, so no
input has a way to set ``is_published`` or ``published_at``.
``update_draft_post`` refuses a post that is published or scheduled
(``post_is_published``): changing what shoppers read is tier B,
``update_published_post``, the same input, proposed for a person to
confirm. It refuses a draft (``post_is_draft``), so each action keeps one
tier.

A post's author is a tenant account (``BlogAuthor.user``) and an AI app acts
for a platform identity, so a draft has none until a person sets it in the
admin, like the category and tags the app left out. Read
``docs/agent-actions.md``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.core.files import File
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.inputs import (
    BoundedListField,
    has_visible_character,
    save_texts,
    texts_input,
)
from agent.actions.paging import PageInputSerializer, page, paged
from agent.actions.registry import Action
from agent.enum import PostState, Tier
from agent.staff import SCOPE_STAFF_BLOG_READ, SCOPE_STAFF_BLOG_WRITE
from blog.enum import BlogPostLevel
from blog.models.category import BlogCategory
from blog.models.post import BlogPost
from blog.models.tag import BlogTag
from blog.serializers.post import (
    MAX_TAGS_PER_POST,
    TranslatedFieldsFieldExtend,
)
from builder.models import MediaAsset
from core.utils.i18n import active_language_code

VIEW_PERMISSION = "blog.view_blogpost"
ADD_PERMISSION = "blog.add_blogpost"
CHANGE_PERMISSION = "blog.change_blogpost"

POST_IS_PUBLISHED = "post_is_published"
POST_IS_DRAFT = "post_is_draft"

#: The longest search text a list read accepts.
SEARCH_MAX_LENGTH = 100


class PostIsPublished(APIException):
    """The post is live or scheduled: an AI app does not change what
    shoppers read without a person confirming it."""

    status_code = status.HTTP_409_CONFLICT
    default_code = POST_IS_PUBLISHED
    default_detail = _(
        "This post is published or scheduled, so it is not changed as a "
        "draft. Propose the change with update_published_post, or edit it in "
        "the admin."
    )


class PostIsDraft(APIException):
    """The post is a draft: ``update_draft_post`` changes it at once, and
    needs no confirmation."""

    status_code = status.HTTP_409_CONFLICT
    default_code = POST_IS_DRAFT
    default_detail = _(
        "This post is a draft, not a published post. A draft is changed "
        "without approval."
    )


class _TagIds(BoundedListField):
    def refuse_too_long(self) -> None:
        raise serializers.ValidationError(
            _("Maximum %(max)d tags allowed per post.") % {"max": self.bound},
            code="too_many_tags",
        )


class _PostFieldsSerializer(serializers.Serializer):
    """What a post's input says beside its texts."""

    category = PrimaryKeyRelatedField(
        queryset=BlogCategory.objects.all(),
        required=False,
        label=_("Category"),
        help_text=_("The id of the post's category."),
    )
    tags = _TagIds(
        child=PrimaryKeyRelatedField(
            queryset=BlogTag.objects.filter(active=True),
        ),
        max_length=MAX_TAGS_PER_POST,
        required=False,
        label=_("Tags"),
        help_text=format_lazy(
            _(
                "The ids of the post's tags: at most {max}. Replaces the "
                "tags the post has."
            ),
            max=MAX_TAGS_PER_POST,
        ),
    )
    cover = PrimaryKeyRelatedField(
        queryset=MediaAsset.objects.all(),
        required=False,
        label=_("Cover"),
        help_text=_(
            "The id of an image in the store's media library, used as the "
            "post's cover. An image cannot be added from a web link."
        ),
    )
    level = serializers.ChoiceField(
        choices=BlogPostLevel.choices,
        required=False,
        label=_("Level"),
        help_text=_(
            "How hard the post is to follow: 1 easy, 2 medium, 3 advanced."
        ),
    )


#: The texts of a post an AI app writes.
_TEXT_NAMES = (
    "title",
    "subtitle",
    "body",
    "seo_title",
    "seo_description",
    "seo_keywords",
)
_PostTexts = texts_input(BlogPost, _TEXT_NAMES)

_TRANSLATIONS_HELP = _(
    "The post's texts by language code: title, subtitle (the excerpt), body "
    "(HTML) and the SEO fields."
)


def _untitled(
    translations: dict[str, dict[str, Any]], *, has: Iterable[str] = ()
) -> dict[str, dict[str, list[StrOrPromise]]] | None:
    """The first language of *translations* left without a title, as a
    field error, or ``None``.

    A title given blank is refused, and a language the post does not
    have yet (any, for a new post) needs one: the storefront and the
    slug read it.
    """
    for language, fields in translations.items():
        if (
            "title" in fields or language not in has
        ) and not has_visible_character(fields.get("title", "")):
            return {language: {"title": [_("A title is required.")]}}
    return None


class CreatePostInputSerializer(_PostFieldsSerializer):
    translations = _PostTexts(label=_("Texts"), help_text=_TRANSLATIONS_HELP)

    def validate_translations(
        self, value: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        if problem := _untitled(value):
            raise serializers.ValidationError(problem, code="title_required")
        return value


class UpdatePostInputSerializer(_PostFieldsSerializer):
    post = PrimaryKeyRelatedField(
        queryset=BlogPost.objects.all(),
        label=_("Post"),
        help_text=_("The id of the post to change."),
    )
    translations = _PostTexts(
        required=False,
        label=_("Texts"),
        help_text=_(
            "The texts to change, by language code. A text left out stays as "
            "it is; a language the post lacks is added."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not any(name in attrs for name in ("translations", *_CHANGES)):
            raise serializers.ValidationError(
                _("Give at least one thing to change."), code="nothing_to_do"
            )
        if problem := _untitled(
            attrs.get("translations", {}),
            has=attrs["post"].get_available_languages(),
        ):
            raise serializers.ValidationError(
                {"translations": problem}, code="title_required"
            )
        return attrs


#: The inputs of an update beside the texts.
_CHANGES = ("category", "tags", "cover", "level")


class PostWriteOutputSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    slug = serializers.CharField()
    is_published = serializers.BooleanField(
        help_text="False for a draft: a person publishes in the admin."
    )
    category = serializers.PrimaryKeyRelatedField(read_only=True)
    tags = serializers.PrimaryKeyRelatedField(many=True, read_only=True)
    main_image_path = serializers.CharField()
    level = serializers.ChoiceField(
        choices=BlogPostLevel.choices, allow_null=True
    )
    translations = TranslatedFieldsFieldExtend(shared_model=BlogPost)


class ListPostsInputSerializer(PageInputSerializer):
    state = serializers.ChoiceField(
        choices=PostState.choices,
        required=False,
        help_text=_("Only posts in this state."),
    )
    search = serializers.CharField(
        max_length=SEARCH_MAX_LENGTH,
        required=False,
        help_text=_("Only posts whose title or address contains this text."),
    )


class GetPostInputSerializer(serializers.Serializer):
    post = PrimaryKeyRelatedField(
        queryset=BlogPost.objects.all(),
        help_text=_("The id of the post to read."),
    )


class PostSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    slug = serializers.CharField()
    title = serializers.SerializerMethodField(
        help_text="In the request's language, else any the post has."
    )
    state = serializers.SerializerMethodField(
        help_text="draft, scheduled or published."
    )
    category = serializers.PrimaryKeyRelatedField(read_only=True)
    published_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

    def get_title(self, post: BlogPost) -> str:
        return post.safe_translation_getter("title", any_language=True) or ""

    def get_state(self, post: BlogPost) -> str:
        return post_state(post)


class PostDetailSerializer(PostSerializer):
    tags = serializers.PrimaryKeyRelatedField(many=True, read_only=True)
    main_image_path = serializers.CharField()
    level = serializers.ChoiceField(
        choices=BlogPostLevel.choices, allow_null=True
    )
    translations = TranslatedFieldsFieldExtend(shared_model=BlogPost)


def _set_texts(post: BlogPost, translations: dict[str, dict[str, Any]]) -> None:
    for language, fields in translations.items():
        post.set_current_language(language)
        for name, text in fields.items():
            setattr(post, name, text)


def _set_cover(post: BlogPost, asset: MediaAsset) -> None:
    """Copy the library image into the post's own file: the library may
    still delete the asset, the post keeps its cover."""
    try:
        stream = asset.file.open("rb")
    except FileNotFoundError:
        raise serializers.ValidationError(
            {"cover": [_("The image file is missing from the media library.")]},
            code="file_missing",
        ) from None
    with stream:
        post.image.save(
            asset.file.name.rsplit("/", 1)[-1], File(stream), save=False
        )


def _set_relations(post: BlogPost, data: dict[str, Any]) -> None:
    if "tags" in data:
        post.tags.set(data["tags"])


def post_state(post: BlogPost) -> PostState:
    """Where *post* stands for shoppers."""
    if not post.is_published:
        return PostState.DRAFT
    if post.published_at is not None and post.published_at > timezone.now():
        return PostState.SCHEDULED
    return PostState.PUBLISHED


def list_posts(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    posts = BlogPost.objects.prefetch_related("translations")
    match data.get("state"):
        case PostState.DRAFT:
            posts = posts.filter(is_published=False)
        case PostState.SCHEDULED:
            posts = posts.scheduled()
        case PostState.PUBLISHED:
            posts = posts.published()
    if search := data.get("search", "").strip():
        posts = posts.filter(
            Q(translations__title__icontains=search) | Q(slug__icontains=search)
        ).distinct()
    return page(posts.order_by("-updated_at", "-id"), data)


def get_post(user: Any, data: dict[str, Any]) -> BlogPost:
    return data["post"]


def create_post(user: Any, data: dict[str, Any]) -> BlogPost:
    post = BlogPost(
        category=data.get("category"),
        level=data.get("level"),
        is_published=False,
    )
    _set_texts(post, data["translations"])
    # The slug comes from the title in the active language.
    post.set_current_language(
        active_language_code()
        if active_language_code() in data["translations"]
        else next(iter(data["translations"]))
    )
    if "cover" in data:
        _set_cover(post, data["cover"])
    post.save()
    _set_relations(post, data)
    return post


def _locked_post(post: BlogPost) -> BlogPost:
    """*post* read again under a row lock: it may have been published,
    changed or deleted since the input was checked."""
    locked = BlogPost.objects.select_for_update().filter(pk=post.pk).first()
    if locked is None:
        # Deleted since: the answer an unknown post gets.
        raise serializers.ValidationError(
            {
                "post": [
                    PrimaryKeyRelatedField.default_error_messages[
                        "does_not_exist"
                    ].format(pk_value=post.pk)
                ]
            },
            code="does_not_exist",
        )
    return locked


def _change_post(data: dict[str, Any], *, published: bool) -> BlogPost:
    """Change the post *data* names, which must be live or scheduled
    (*published*) or a draft."""
    with transaction.atomic():
        post = _locked_post(data["post"])
        if post.is_published != published:
            raise PostIsDraft() if published else PostIsPublished()
        if "category" in data:
            post.category = data["category"]
        if "level" in data:
            post.level = data["level"]
        if "cover" in data:
            _set_cover(post, data["cover"])
        post.save()
        save_texts(post, data.get("translations", {}))
        _set_relations(post, data)
    return post


def update_draft_post(user: Any, data: dict[str, Any]) -> BlogPost:
    return _change_post(data, published=False)


def update_published_post(user: Any, data: dict[str, Any]) -> BlogPost:
    return _change_post(data, published=True)


def published_post_now(data: dict[str, Any]) -> dict[str, Any]:
    """What ``update_published_post`` would overwrite, by input field, read
    under the post's row lock. A draft is refused here, so it is never
    proposed (``post_is_draft``).

    The admin saves the post before its translations and tags, so the lock
    on the post holds back an edit of those too.
    """
    post = _locked_post(data["post"])
    if not post.is_published:
        raise PostIsDraft()
    now: dict[str, Any] = {}
    if "translations" in data:
        rows = {row.language_code: row for row in post.translations.all()}
        now["translations"] = {
            language: {
                name: getattr(rows.get(language), name, None) for name in texts
            }
            for language, texts in data["translations"].items()
        }
    if "category" in data:
        now["category"] = post.category_id
    if "level" in data:
        now["level"] = post.level
    if "tags" in data:
        now["tags"] = list(
            post.tags.order_by("pk").values_list("pk", flat=True)
        )
    if "cover" in data:
        now["cover"] = post.image.name
    return now


LIST_POSTS = Action(
    name="list_posts",
    title=_("List blog posts"),
    description=_(
        "Lists the store's blog posts, most recently changed first, with "
        "their state (draft, scheduled or published). Use it to find a "
        "draft to continue before creating another. Read a post's texts "
        "with get_post."
    ),
    scope=SCOPE_STAFF_BLOG_READ,
    permission=VIEW_PERMISSION,
    tier=Tier.A,
    input_serializer=ListPostsInputSerializer,
    output_serializer=paged(PostSerializer),
    run=list_posts,
    features=("blog",),
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

GET_POST = Action(
    name="get_post",
    title=_("Read a blog post"),
    description=_(
        "Reads one blog post: its state, the texts of every language, its "
        "category, tags and cover."
    ),
    scope=SCOPE_STAFF_BLOG_READ,
    permission=VIEW_PERMISSION,
    tier=Tier.A,
    input_serializer=GetPostInputSerializer,
    output_serializer=PostDetailSerializer,
    run=get_post,
    features=("blog",),
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

CREATE_POST = Action(
    name="create_post",
    title=_("Create a blog post as a draft"),
    description=_(
        "Creates a blog post as a draft: its texts per language, and "
        "optionally a category, tags, a level and a cover image from the "
        "media library. A draft is not visible to shoppers; a person publishes it "
        "in the admin, so this can never publish. Call it once per post."
    ),
    scope=SCOPE_STAFF_BLOG_WRITE,
    permission=ADD_PERMISSION,
    tier=Tier.A,
    input_serializer=CreatePostInputSerializer,
    output_serializer=PostWriteOutputSerializer,
    run=create_post,
    features=("blog",),
    # It adds a draft and changes nothing that exists; a second call adds
    # a second draft.
    destructive_hint=False,
    idempotent_hint=False,
    audit_fields=("category", "tags", "cover"),
)

UPDATE_DRAFT_POST = Action(
    name="update_draft_post",
    title=_("Change a blog post draft"),
    description=_(
        "Changes a draft blog post: texts, category, tags, level or cover "
        "image. "
        "Only what is given changes. A post that is published or scheduled "
        "is refused (post_is_published): change it with "
        "update_published_post, which a person approves."
    ),
    scope=SCOPE_STAFF_BLOG_WRITE,
    permission=CHANGE_PERMISSION,
    tier=Tier.A,
    input_serializer=UpdatePostInputSerializer,
    output_serializer=PostWriteOutputSerializer,
    run=update_draft_post,
    features=("blog",),
    # It overwrites the draft's texts; the same call again changes nothing
    # more.
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("post", "category", "tags", "cover"),
)

UPDATE_PUBLISHED_POST = Action(
    name="update_published_post",
    title=_("Change a published blog post"),
    description=_(
        "Asks to change a published or scheduled blog post: texts, category, "
        "tags, level or cover image. Only what is given changes, and shoppers see "
        "nothing new until a person approves it in the store admin (the "
        "answer gives the page, adminUrl). A draft is refused "
        "(post_is_draft): change it with update_draft_post."
    ),
    scope=SCOPE_STAFF_BLOG_WRITE,
    permission=CHANGE_PERMISSION,
    tier=Tier.B,
    input_serializer=UpdatePostInputSerializer,
    output_serializer=PostWriteOutputSerializer,
    run=update_published_post,
    current_state=published_post_now,
    features=("blog",),
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("post", "category", "tags", "cover"),
)

ACTIONS: tuple[Action, ...] = (
    LIST_POSTS,
    GET_POST,
    CREATE_POST,
    UPDATE_DRAFT_POST,
    UPDATE_PUBLISHED_POST,
)
