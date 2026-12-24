from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from parler_rest.utils import create_translated_fields_serializer
from rest_framework import serializers

from blog.models.post import BlogPost
from blog.models.series import BlogSeries
from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended


@extend_schema_field(generate_schema_multi_lang(BlogSeries, fields=("name",)))
class SeriesNameTranslationsField(TranslatedFieldExtended):
    pass


@extend_schema_field(generate_schema_multi_lang(BlogPost, fields=("title",)))
class PartTitleTranslationsField(TranslatedFieldExtended):
    pass


class BlogPostSeriesPartSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[BlogPost]
):
    """What a link to another part of a series needs."""

    translations = PartTitleTranslationsField(
        shared_model=BlogPost,
        serializer_class=create_translated_fields_serializer(
            BlogPost,
            related_name="translations",
            meta={"fields": ["title"]},
        ),
    )

    class Meta:
        model = BlogPost
        fields = ("id", "slug", "translations")


class BlogPostSeriesSerializer(serializers.Serializer):
    """Where one post stands in its series, for the caller."""

    id = serializers.IntegerField()
    translations = SeriesNameTranslationsField(shared_model=BlogSeries)
    position = serializers.IntegerField()
    total = serializers.IntegerField()
    previous = BlogPostSeriesPartSerializer(allow_null=True)
    next = BlogPostSeriesPartSerializer(allow_null=True)
