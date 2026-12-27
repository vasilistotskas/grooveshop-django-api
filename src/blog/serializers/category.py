from typing import cast

from django.utils.translation import gettext_lazy as _
from drf_spectacular.helpers import lazy_serializer
from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from parler_rest.utils import create_translated_fields_serializer
from rest_framework import serializers

from blog import icons
from blog.models.category import BlogCategory
from builder.errors import StorefrontUnavailableError
from core.api.image_field import MainImageSizeMixin
from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended
from videos.serializers import EmbeddedVideosMixin

# The intro and footer texts and the SEO copy belong to the category's own
# page (the detail). A list of categories, and every place one is embedded
# (a category's children and ancestors, a post's category), carries only
# what names and describes it: the rich texts would otherwise travel, in
# both languages, with every menu and every post page.
LIST_TRANSLATED_FIELDS = ("name", "description")


@extend_schema_field(generate_schema_multi_lang(BlogCategory))
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    pass


@extend_schema_field(
    generate_schema_multi_lang(BlogCategory, fields=LIST_TRANSLATED_FIELDS)
)
class ListTranslatedFieldsField(TranslatedFieldExtended):
    pass


def _list_translations() -> ListTranslatedFieldsField:
    """The translations a list or an embedded category carries."""
    return ListTranslatedFieldsField(
        shared_model=BlogCategory,
        serializer_class=create_translated_fields_serializer(
            BlogCategory,
            related_name="translations",
            meta={"fields": list(LIST_TRANSLATED_FIELDS)},
        ),
    )


class BlogCategorySerializer(
    MainImageSizeMixin,
    TranslatableModelSerializer,
    serializers.ModelSerializer[BlogCategory],
):
    translations = _list_translations()
    post_count = serializers.SerializerMethodField()
    has_children = serializers.SerializerMethodField()

    def get_post_count(self, obj: BlogCategory) -> int:
        """
        Return post count from annotation if available, otherwise query.

        Uses _post_count annotation from BlogCategoryManager.for_list().
        """
        if hasattr(obj, "_post_count"):
            return cast(int, obj._post_count)
        return obj.blog_posts.filter(is_published=True).count()

    def get_has_children(self, obj: BlogCategory) -> bool:
        """
        Return has_children from annotation if available, otherwise query.

        Uses _has_children annotation from BlogCategoryManager.for_list().
        """
        if hasattr(obj, "_has_children"):
            return cast(bool, obj._has_children)
        return obj.get_children().exists()

    class Meta:
        model = BlogCategory
        fields = (
            "id",
            "translations",
            "slug",
            "parent",
            "level",
            "sort_order",
            "post_count",
            "has_children",
            "main_image_path",
            "main_image_width",
            "main_image_height",
            "icon",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "sort_order",
            "level",
            "post_count",
            "has_children",
            "main_image_path",
            "main_image_width",
            "main_image_height",
            "icon",
            "created_at",
            "updated_at",
        )


class BlogCategoryDetailSerializer(EmbeddedVideosMixin, BlogCategorySerializer):
    translations = TranslatedFieldsFieldExtend(shared_model=BlogCategory)
    children = serializers.SerializerMethodField()
    ancestors = serializers.SerializerMethodField()
    siblings_count = serializers.SerializerMethodField()
    descendants_count = serializers.SerializerMethodField()
    recursive_post_count = serializers.SerializerMethodField()
    category_path = serializers.SerializerMethodField()

    @extend_schema_field(
        lazy_serializer("blog.serializers.category.BlogCategorySerializer")(
            many=True
        )
    )
    def get_children(self, obj: BlogCategory):
        if obj.get_children().exists():
            return BlogCategorySerializer(
                obj.get_children(), many=True, context=self.context
            ).data
        return []

    @extend_schema_field(
        lazy_serializer("blog.serializers.category.BlogCategorySerializer")(
            many=True
        )
    )
    def get_ancestors(self, obj: BlogCategory):
        ancestors = obj.get_ancestors()
        return BlogCategorySerializer(
            ancestors, many=True, context=self.context
        ).data

    def get_siblings_count(self, obj: BlogCategory) -> int:
        return obj.get_siblings().count()

    def get_descendants_count(self, obj: BlogCategory) -> int:
        return obj.get_descendants().count()

    def get_recursive_post_count(self, obj: BlogCategory) -> int:
        return obj.recursive_post_count

    def get_category_path(self, obj: BlogCategory) -> str:
        ancestors = obj.get_ancestors(include_self=True)
        return " > ".join(
            [
                ancestor.safe_translation_getter("name", any_language=True)
                or "Unnamed"
                for ancestor in ancestors
            ]
        )

    class Meta(BlogCategorySerializer.Meta):
        fields = (
            *BlogCategorySerializer.Meta.fields,
            "embedded_videos",
            "children",
            "ancestors",
            "siblings_count",
            "descendants_count",
            "recursive_post_count",
            "category_path",
            "tree_id",
            "uuid",
        )
        read_only_fields = (
            *BlogCategorySerializer.Meta.read_only_fields,
            "children",
            "ancestors",
            "siblings_count",
            "descendants_count",
            "recursive_post_count",
            "category_path",
            "tree_id",
            "uuid",
        )


class BlogCategoryWriteSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[BlogCategory]
):
    translations = TranslatedFieldsFieldExtend(shared_model=BlogCategory)

    def validate_parent(self, value: BlogCategory) -> BlogCategory:
        if value and self.instance:
            if value == self.instance:
                raise serializers.ValidationError(
                    _("Category cannot be its own parent."),
                    code="category_own_parent",
                )
            if value in self.instance.get_descendants():
                raise serializers.ValidationError(
                    _("Category cannot have a descendant as parent."),
                    code="category_descendant_parent",
                )
        return value

    def validate_icon(self, value: str) -> str:
        """``blog.icons.check_icon``: a changed icon the catalogue does
        not offer is a 400, one that cannot be checked a 503."""
        saved = self.instance.icon if self.instance is not None else ""
        match icons.check_icon(value, saved=saved):
            case icons.IconCheck.UNKNOWN:
                raise serializers.ValidationError(
                    icons.UNKNOWN_ICON_MESSAGE, code=icons.IconCheck.UNKNOWN
                )
            case icons.IconCheck.UNAVAILABLE:
                raise StorefrontUnavailableError()
        return value

    def validate_slug(self, value: str) -> str:
        if not value:
            raise serializers.ValidationError(
                _("Slug is required."), code="slug_required"
            )

        queryset = BlogCategory.objects.filter(slug=value)
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError(
                _("A post with this slug already exists."), code="slug_taken"
            )

        return value

    class Meta:
        model = BlogCategory
        fields = (
            "translations",
            "slug",
            "parent",
            "sort_order",
            "image",
            "icon",
        )
        read_only_fields = ("sort_order",)


class BlogCategoryReorderItemSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text=_("Category ID"))
    sort_order = serializers.IntegerField(
        help_text=_("Where it goes among the others: the lowest comes first")
    )


class BlogCategoryReorderRequestSerializer(serializers.Serializer):
    categories = serializers.ListField(
        child=BlogCategoryReorderItemSerializer(),
        help_text=_("List of categories with new sort orders"),
    )

    def validate_categories(
        self,
        value: list[dict[str, int]],
    ) -> list[dict[str, int]]:
        if not value:
            raise serializers.ValidationError(
                _("At least one category is required."),
                code="categories_required",
            )

        category_ids = [item["id"] for item in value]
        if len(category_ids) != len(set(category_ids)):
            raise serializers.ValidationError(
                _("Duplicate category IDs are not allowed."),
                code="duplicate_category_ids",
            )

        existing_ids = set(
            BlogCategory.objects.filter(id__in=category_ids).values_list(
                "id", flat=True
            )
        )
        missing_ids = set(category_ids) - existing_ids
        if missing_ids:
            raise serializers.ValidationError(
                _("Categories with IDs %(missing_ids)s do not exist.")
                % {"missing_ids": missing_ids},
                code="categories_not_found",
            )
        return value


class BlogCategoryReorderResponseSerializer(serializers.Serializer):
    updated_count = serializers.IntegerField(
        help_text=_("Number of categories updated")
    )
    message = serializers.CharField(help_text=_("Success message"))


class BlogPostCategorySerializer(BlogCategoryDetailSerializer):
    """A post's category: the detail's tree fields, the list's texts."""

    translations = _list_translations()
