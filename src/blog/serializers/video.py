from rest_framework import serializers

from blog.models.video import YouTubeVideo
from core.api.url_field import WebURLField


class BlogPostVideoSerializer(serializers.ModelSerializer[YouTubeVideo]):
    """A video a post embeds, as a search engine is told about it
    (schema.org ``VideoObject``)."""

    upload_date = serializers.DateTimeField(
        source="published_at", read_only=True
    )
    embed_url = WebURLField(read_only=True)

    class Meta:
        model = YouTubeVideo
        fields = (
            "video_id",
            "name",
            "description",
            "thumbnail_url",
            "upload_date",
            "duration",
            "embed_url",
        )
        read_only_fields = fields
