from django.utils.translation import gettext_lazy as _
from rest_framework import serializers


class BlogLikeResponseSerializer(serializers.Serializer):
    likes_count = serializers.IntegerField(help_text=_("Total likes received"))
    user_has_liked = serializers.BooleanField(
        help_text=_("Whether the current user has liked this post or comment")
    )
