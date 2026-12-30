from datetime import timedelta
from functools import cached_property
from typing import Any

from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.helpers import lazy_serializer
from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from rest_framework import serializers
from rest_framework.relations import (
    ManyRelatedField,
    PrimaryKeyRelatedField,
    RelatedField,
)

from blog import tasks as blog_tasks
from blog.emails import alert_post_title
from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from blog.serializers.post import BlogPostSerializer
from core import store_settings
from core.api.schema import generate_schema_multi_lang
from core.utils.i18n import active_language_code
from core.utils.serializers import TranslatedFieldExtended
from loyalty import reading
from loyalty.models import ReadingStreak
from tenant import celery as tenant_celery
from tenant.membership import is_store_staff, owns_rows_here
from user.serializers.account import UserPublicSerializer

User = get_user_model()


#: A comment's author as the public identity, ``null`` once the account is
#: deleted (``BlogComment.user`` is ``SET_NULL``).
_AUTHOR_OR_NULL = {
    "allOf": [{"$ref": "#/components/schemas/UserPublic"}],
    "nullable": True,
}


def _author(comment: BlogComment) -> dict[str, Any] | None:
    if comment.user is None:
        return None
    return UserPublicSerializer(comment.user).data


@extend_schema_field(generate_schema_multi_lang(BlogComment))
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    pass


class BlogCommentSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[BlogComment]
):
    # PUBLIC serializer: these endpoints serve anonymous readers, and
    # the account serializer carries email/phone/address/birth_date.
    # ``null`` once the author deleted their account: ``BlogComment.user``
    # is ``SET_NULL``, so the comment outlives it.
    user = UserPublicSerializer(read_only=True, allow_null=True)
    reading_badge = serializers.SerializerMethodField()
    content_preview = serializers.SerializerMethodField(
        help_text=_("First 150 characters of the comment content")
    )
    is_reply = serializers.SerializerMethodField(
        help_text=_("Whether this comment is a reply to another comment")
    )
    has_replies = serializers.SerializerMethodField(
        help_text=_("Whether this comment has approved replies"),
    )
    is_edited = serializers.SerializerMethodField(
        help_text=_("Whether this comment has been edited")
    )
    user_has_liked = serializers.SerializerMethodField(
        help_text=_("Whether the current user has liked this comment")
    )
    translations = TranslatedFieldsFieldExtend(shared_model=BlogComment)

    @cached_property
    def _badge(self):
        terms = reading.current_terms()
        if terms is None:
            return None
        language = active_language_code().upper()
        name = store_settings.store_setting(
            f"LOYALTY_STREAK_BADGE_{language}"
        ).strip()
        return (name, terms, timezone.localdate()) if name else None

    def get_reading_badge(self, obj: BlogComment) -> str | None:
        if self._badge is None or obj.user is None:
            return None
        name, terms, today = self._badge
        try:
            row = obj.user.reading_streak
        except ReadingStreak.DoesNotExist:
            return None
        if row.show_badge and reading.current_run(row, today, terms).days:
            return name
        return None

    def get_content_preview(self, obj: BlogComment) -> str | None:
        content = obj.safe_translation_getter("content", any_language=True)
        if content:
            return content[:150] + "..." if len(content) > 150 else content
        return None

    def get_is_reply(self, obj: BlogComment) -> bool:
        return obj.parent is not None

    @extend_schema_field(serializers.BooleanField())
    def get_has_replies(self, obj: BlogComment) -> bool:
        # List/detail views annotate `has_replies` via an Exists() subquery in
        # the viewset's get_queryset() for O(1) per row. Create/update paths
        # return the raw model instance without the annotation, so fall back
        # to a direct EXISTS check there (one query, only on write).
        annotated = getattr(obj, "has_replies", None)
        if isinstance(annotated, bool):
            return annotated
        return obj.get_children().filter(approved=True).exists()

    def get_is_edited(self, obj: BlogComment) -> bool:
        return obj.updated_at > obj.created_at + timedelta(minutes=5)

    def get_user_has_liked(self, obj: BlogComment) -> bool:
        request = self.context.get("request")
        if (
            request
            and request.user.is_authenticated
            and owns_rows_here(request.user)
        ):
            return obj.likes.filter(id=request.user.id).exists()
        return False

    class Meta:
        model = BlogComment
        fields = (
            "id",
            "translations",
            "user",
            "reading_badge",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
        )
        read_only_fields = (
            "id",
            "user",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
        )


class BlogCommentDetailSerializer(BlogCommentSerializer):
    post = serializers.SerializerMethodField(
        help_text=_("Basic information about the blog post")
    )
    parent_comment = serializers.SerializerMethodField(
        help_text=_("Parent comment if this is a reply")
    )
    children_comments = serializers.SerializerMethodField(
        help_text=_("Direct approved child comments (replies)")
    )
    ancestors_path = serializers.SerializerMethodField(
        help_text=_("Path from root comment to this comment")
    )
    tree_position = serializers.SerializerMethodField(
        help_text=_("Position information in the comment tree")
    )

    @extend_schema_field(
        lazy_serializer("blog.serializers.post.BlogPostSerializer")()
    )
    def get_post(self, obj: BlogComment):
        return BlogPostSerializer(obj.post, context=self.context).data

    @extend_schema_field(
        {
            "type": "object",
            "nullable": True,
            "properties": {
                "id": {"type": "integer"},
                "content_preview": {"type": "string"},
                "user": _AUTHOR_OR_NULL,
                "created_at": {"type": "string", "format": "date-time"},
            },
            "required": ["id", "content_preview", "user", "created_at"],
        }
    )
    def get_parent_comment(self, obj: BlogComment):
        parent = obj.parent
        if parent is None:
            return None
        preview = self.get_content_preview(parent)
        request = self.context.get("request")
        # Approval is read after the text: an edit that commits between the
        # two reads then hides the parent instead of showing its new text.
        if not (request and is_store_staff(request.user)) and not (
            BlogComment.objects.filter(pk=parent.pk, approved=True).exists()
        ):
            return None
        return {
            "id": parent.id,
            "content_preview": preview,
            "user": _author(parent),
            "created_at": parent.created_at,
        }

    @extend_schema_field(
        lazy_serializer("blog.serializers.comment.BlogCommentSerializer")(
            many=True
        )
    )
    def get_children_comments(self, obj: BlogComment):
        request = self.context.get("request")
        children = (
            obj.get_children()
            .select_related("user__reading_streak")
            .order_by("created_at")
        )

        if not (request and is_store_staff(request.user)):
            children = children.filter(approved=True)

        if children.exists():
            return BlogCommentSerializer(
                children, many=True, context=self.context
            ).data
        return []

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "content_preview": {"type": "string"},
                    "user": _AUTHOR_OR_NULL,
                },
                "required": ["id", "content_preview", "user"],
            },
        }
    )
    def get_ancestors_path(self, obj: BlogComment):
        request = self.context.get("request")
        ancestors = obj.get_ancestors().select_related("user")

        if not (request and is_store_staff(request.user)):
            ancestors = ancestors.filter(approved=True)

        return [
            {
                "id": ancestor.id,
                "content_preview": self.get_content_preview(ancestor),
                "user": _author(ancestor),
            }
            for ancestor in ancestors
        ]

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "level": {"type": "integer"},
                "tree_id": {"type": "integer"},
                "approved_descendants_count": {"type": "integer"},
                "siblings_count": {"type": "integer"},
            },
            "required": [
                "level",
                "tree_id",
                "approved_descendants_count",
                "siblings_count",
            ],
        }
    )
    def get_tree_position(self, obj: BlogComment):
        return {
            "level": obj.level,
            "tree_id": obj.tree_id,
            "approved_descendants_count": obj.approved_descendants_count,
            "siblings_count": obj.get_siblings().filter(approved=True).count(),
        }

    class Meta(BlogCommentSerializer.Meta):
        fields = (
            *BlogCommentSerializer.Meta.fields,
            "post",
            "parent_comment",
            "children_comments",
            "ancestors_path",
            "tree_position",
        )


class BlogCommentWriteSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[BlogComment]
):
    user = PrimaryKeyRelatedField(read_only=True)
    post = PrimaryKeyRelatedField(queryset=BlogPost.objects.all())
    # ``parent`` is also DRF's ``Field.parent`` (the owning serializer), so
    # the declared field needs its own annotation; the stubs type a related
    # field's constructor as ``RelatedField | ManyRelatedField``. It overrides
    # nothing: DRF takes a declared field off the class.
    parent: RelatedField | ManyRelatedField = PrimaryKeyRelatedField(  # ty: ignore[incompatible-attribute-override]
        queryset=BlogComment.objects.all(), required=False, allow_null=True
    )
    translations = TranslatedFieldsFieldExtend(shared_model=BlogComment)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Both relations are caller-supplied ids, so both are scoped to
        # what this caller may see. Unscoped, `post` accepted a DRAFT
        # (anyone could plant a comment on an unreleased post) and
        # `parent` accepted a comment on one, which is the id a thread
        # read-back needs. Staff keep the full set via `visible_to`.
        request = self.context.get("request")
        user = getattr(request, "user", None)
        visible_posts = BlogPost.objects.visible_to(user)
        post_field, parent_field = self.fields["post"], self.fields["parent"]
        assert isinstance(post_field, PrimaryKeyRelatedField)
        assert isinstance(parent_field, PrimaryKeyRelatedField)
        post_field.queryset = visible_posts
        parent_queryset = BlogComment.objects.filter(post__in=visible_posts)
        if not is_store_staff(user):
            parent_queryset = parent_queryset.filter(approved=True)
        parent_field.queryset = parent_queryset

    def validate(self, attrs):
        # Checked here and not in `validate_parent`, which read the post
        # out of `initial_data`: on a PATCH that sent only `parent` there
        # was no `post` key, both branches fell through, and the check
        # silently passed — so a caller could re-parent their own public
        # comment onto a comment on someone else's draft. `attrs` carries
        # the resolved objects, and falling back to the instance means an
        # update is checked against its EFFECTIVE post, whether or not
        # the payload restated it.
        parent = attrs.get("parent", getattr(self.instance, "parent", None))
        post = attrs.get("post", getattr(self.instance, "post", None))
        if (
            parent is not None
            and post is not None
            and parent.post_id != post.pk
        ):
            raise serializers.ValidationError(
                {"parent": _("Parent comment must belong to the same post.")},
                code="parent_comment_mismatch",
            )
        return attrs

    def create(self, validated_data: Any) -> BlogComment:
        if "user" not in validated_data:
            validated_data["user"] = self.context["request"].user

        return super().create(validated_data)

    def save(self, **kwargs):
        """Publish a new comment, or hold it for the store's approval.

        With ``BLOG_COMMENTS_MODERATION_ENABLED`` on, a new comment
        waits, and an owner's change to the text, post or parent of an
        approved one sends it back to waiting; an update that changes
        nothing, and a staff edit, leave it alone. Staff are emailed once
        per entry into waiting. With it off a new comment is published
        and an edit never changes ``approved``, so a comment held earlier
        stays held until staff approve it.

        The rule lives here because this is the one write path for a
        shopper, and because parler pops the translations out of
        ``validated_data`` inside ``super().save()``.
        """
        created = self.instance is None
        moderated = store_settings.store_setting(
            "BLOG_COMMENTS_MODERATION_ENABLED"
        )
        held = moderated and (created or self._owner_changed_the_comment())
        if held:
            kwargs["approved"] = False
        elif created:
            kwargs["approved"] = True

        comment = super().save(**kwargs)
        if held:
            tenant_celery.dispatch_on_commit(
                blog_tasks.send_comment_pending_alert,
                kwargs={
                    "comment_id": comment.pk,
                    "post_title": alert_post_title(comment),
                },
            )
        return comment

    def _owner_changed_the_comment(self) -> bool:
        comment = self.instance
        assert comment is not None  # only an update asks
        if not comment.approved:
            return False
        user = self.context["request"].user
        # Staff first: their ids come from the platform's accounts, so one
        # can equal a customer's without being that person.
        if is_store_staff(user) or comment.user_id != user.pk:
            return False
        data = self.validated_data
        # Moving it to another post or thread is a change too: it was
        # approved where it stood.
        if "post" in data and data["post"].pk != comment.post_id:
            return True
        if "parent" in data:
            parent_id = data["parent"].pk if data["parent"] else None
            if parent_id != comment.parent_id:
                return True
        for language, fields in (data.get("translations") or {}).items():
            if "content" not in fields:
                continue
            current = comment.safe_translation_getter(
                "content", language_code=language, any_language=False
            )
            if (fields["content"] or "") != (current or ""):
                return True
        return False

    class Meta:
        model = BlogComment
        fields = (
            "translations",
            "user",
            "post",
            "parent",
        )
        read_only_fields = ("user",)


class BlogCommentLikedCommentsRequestSerializer(serializers.Serializer):
    comment_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text=_("List of comment IDs to check like status for"),
    )

    def validate_comment_ids(self, value: list) -> list:
        if not value:
            raise serializers.ValidationError(
                _("At least one comment ID is required."),
                code="comment_ids_required",
            )
        if len(value) > 100:
            raise serializers.ValidationError(
                _("Cannot check more than 100 comments at once."),
                code="too_many_comment_ids",
            )
        return value


class BlogCommentLikedCommentsResponseSerializer(serializers.Serializer):
    liked_comment_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text=_("List of comment IDs that are liked by the current user"),
    )
