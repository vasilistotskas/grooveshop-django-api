from django.utils.translation import gettext_lazy as _
from drf_spectacular.helpers import lazy_serializer
from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from blog.models.author import (
    PROFILE_URL_MAX_LENGTH,
    PROFILE_URL_VALIDATOR,
    PROFILE_URLS_MAX,
    BlogAuthor,
)
from core.api.schema import generate_schema_multi_lang
from core.api.url_field import WebURLField
from core.utils.serializers import TranslatedFieldExtended
from user.serializers.account import UserPublicSerializer
from videos.serializers import EmbeddedVideosMixin
lazy from blog.serializers.post import BlogPostSerializer


@extend_schema_field(generate_schema_multi_lang(BlogAuthor))
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    pass


class BlogAuthorSerializer(
    EmbeddedVideosMixin,
    TranslatableModelSerializer,
    serializers.ModelSerializer[BlogAuthor],
):
    user = PrimaryKeyRelatedField(read_only=True)
    translations = TranslatedFieldsFieldExtend(shared_model=BlogAuthor)
    website = serializers.SerializerMethodField()
    # Read-only here so the schema states it on every author read: the
    # list is always there, empty when the author has none.
    same_as = serializers.ListField(
        child=WebURLField(max_length=PROFILE_URL_MAX_LENGTH),
        read_only=True,
        help_text=_(
            "Links to the author's public profiles on other sites, such as"
            " LinkedIn, X or Instagram. Search engines use them to tell"
            " who wrote the article."
        ),
    )

    @extend_schema_field(
        {
            "type": "string",
            "nullable": True,
            "maxLength": 200,
            "description": _("URL link or empty string"),
        }
    )
    def get_website(self, obj) -> str | None:
        return obj.website

    class Meta:
        model = BlogAuthor
        fields = (
            "translations",
            "embedded_videos",
            "id",
            "uuid",
            "user",
            "website",
            "same_as",
            "created_at",
            "updated_at",
            "number_of_posts",
            "total_likes_received",
        )
        read_only_fields = (
            "created_at",
            "updated_at",
            "uuid",
            "number_of_posts",
            "total_likes_received",
        )


class BlogAuthorDetailSerializer(BlogAuthorSerializer):
    # PUBLIC serializer: these endpoints serve anonymous readers, and
    # the account serializer carries email/phone/address/birth_date.
    user = UserPublicSerializer(read_only=True)
    recent_posts = serializers.SerializerMethodField()
    top_posts = serializers.SerializerMethodField()

    class Meta(BlogAuthorSerializer.Meta):
        fields = (
            *BlogAuthorSerializer.Meta.fields,
            "recent_posts",
            "top_posts",
        )

    def _visible_posts(self, obj: BlogAuthor):
        """The author's posts this caller may see.

        ``obj.blog_posts`` is the raw reverse accessor, which bypasses
        ``BlogPostQuerySet.visible_to`` entirely — the manager's own
        docstring warns about exactly this. Both methods below listed it
        unfiltered, so an anonymous GET on an author returned that
        author's DRAFTS with their full body, while the post detail
        route correctly 404s for the same id. And because
        ``BlogPostDetailSerializer.get_author`` embeds this serializer,
        every published post leaked its author's drafts too.
        """
        request = self.context.get("request")
        return obj.blog_posts.for_list().visible_to(
            getattr(request, "user", None)
        )

    @extend_schema_field(
        lazy_serializer("blog.serializers.post.BlogPostSerializer")(many=True)
    )
    def get_recent_posts(self, obj: BlogAuthor):
        recent_posts = self._visible_posts(obj).order_by("-created_at")[:3]
        return BlogPostSerializer(
            recent_posts, many=True, context=self.context
        ).data

    @extend_schema_field(
        lazy_serializer("blog.serializers.post.BlogPostSerializer")(many=True)
    )
    def get_top_posts(self, obj: BlogAuthor):
        top_posts = self._visible_posts(obj).order_by(
            "-view_count", "-likes_count"
        )[:3]
        return BlogPostSerializer(
            top_posts, many=True, context=self.context
        ).data


class BlogAuthorWriteSerializer(
    TranslatableModelSerializer,
    serializers.ModelSerializer[BlogAuthor],
):
    # `user` is admin-assigned: BlogAuthorViewSet gates create/update/destroy
    # behind IsAdminUser, so admins legitimately need to pick which user
    # owns each author profile. (Mass-assignment is not a risk here because
    # only admins reach the write path.)
    translations = TranslatedFieldsFieldExtend(shared_model=BlogAuthor)
    # Declared, not generated: DRF maps the array's items to its own
    # URLField, which accepts ``ftp:`` and leaves the model's scheme
    # validator behind.
    same_as = serializers.ListField(
        child=WebURLField(
            max_length=PROFILE_URL_MAX_LENGTH,
            validators=[PROFILE_URL_VALIDATOR],
        ),
        max_length=PROFILE_URLS_MAX,
        required=False,
    )

    class Meta:
        model = BlogAuthor
        fields = (
            "translations",
            "user",
            "website",
            "same_as",
        )

    def validate_website(self, value: str) -> str:
        if value and not (value.startswith(("http://", "https://"))):
            raise serializers.ValidationError(
                _("Website must start with http:// or https://"),
                code="website_scheme_invalid",
            )
        return value

    def validate(self, attrs):
        # Reject duplicates explicitly so callers get a clean 400 — the
        # model's unique=True on `user` would otherwise produce a 500
        # from an IntegrityError on save.
        user = attrs.get("user")
        if (
            user is not None
            and self.instance is None
            and BlogAuthor.objects.filter(user=user).exists()
        ):
            raise serializers.ValidationError(
                {"user": _("This user already has an author profile.")},
                code="author_profile_exists",
            )
        return attrs
