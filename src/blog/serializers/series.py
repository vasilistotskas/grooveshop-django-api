from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from blog.models.post import BlogPost
from blog.models.series import BlogSeries
from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended


@extend_schema_field(generate_schema_multi_lang(BlogSeries, fields=("name",)))
class SeriesNameTranslationsField(TranslatedFieldExtended):
    pass


@extend_schema_field(generate_schema_multi_lang(BlogPost, fields=("title",)))
class PartTitlesField(serializers.DictField):
    """A part's titles by language, as ``blog.series_place`` read them."""


class BlogPostSeriesPartSerializer(serializers.Serializer):
    """What a link to another part of a series needs."""

    id = serializers.IntegerField()
    slug = serializers.CharField()
    translations = PartTitlesField()


class BlogPostSeriesSerializer(serializers.Serializer):
    """Where one post stands in its series, for the caller."""

    id = serializers.IntegerField()
    translations = SeriesNameTranslationsField(shared_model=BlogSeries)
    position = serializers.IntegerField()
    total = serializers.IntegerField()
    previous = BlogPostSeriesPartSerializer(allow_null=True)
    next = BlogPostSeriesPartSerializer(allow_null=True)
