import importlib

from django.db import models
from django.utils.translation import gettext_lazy as _
from drf_spectacular.helpers import lazy_serializer
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from product.models import Product
from tag.models import Tag, TaggedItem
from tag.models.tagged_item import (
    CONTENT_OBJECT_NOT_FOUND,
    CONTENT_OBJECT_NOT_FOUND_MESSAGE,
    content_object_exists,
)
from tag.serializers.tag import TagDetailSerializer, TagSerializer

#: The serializer of each model a generic relation may point at. Product is
#: the only one, so the field is declared as exactly its serializer: what
#: ``to_representation`` returns, which a storefront parser can trust.
CONTENT_OBJECT_SERIALIZERS: dict[type[models.Model], str] = {
    Product: "product.serializers.product.ProductSerializer",
}


@extend_schema_field(
    lazy_serializer(CONTENT_OBJECT_SERIALIZERS[Product])(read_only=True)
)
class ContentObjectRelatedField(serializers.RelatedField):
    def to_representation(self, value):
        for model_cls, serializer_path in CONTENT_OBJECT_SERIALIZERS.items():
            if isinstance(value, model_cls):
                module_path, cls_name = serializer_path.rsplit(".", 1)
                module = importlib.import_module(module_path)
                serializer_cls = getattr(module, cls_name)
                return serializer_cls(value).data

        raise ValueError(f"Unexpected type of object: {type(value).__name__}")


class TaggedItemSerializer(serializers.ModelSerializer[TaggedItem]):
    tag = TagSerializer(read_only=True)
    content_object = ContentObjectRelatedField(read_only=True)
    content_type_name = serializers.CharField(
        source="content_type.model",
        read_only=True,
        help_text=_("Name of the content type"),
    )

    class Meta:
        model = TaggedItem
        fields = [
            "id",
            "tag",
            "content_type",
            "content_type_name",
            "object_id",
            "content_object",
            "created_at",
            "updated_at",
            "uuid",
        ]
        read_only_fields = (
            "created_at",
            "updated_at",
            "uuid",
        )


class TaggedItemDetailSerializer(TaggedItemSerializer):
    tag = TagDetailSerializer(read_only=True)

    class Meta(TaggedItemSerializer.Meta):
        fields = TaggedItemSerializer.Meta.fields


class TaggedItemWriteSerializer(serializers.ModelSerializer[TaggedItem]):
    tag_id = serializers.IntegerField(
        write_only=True,
        help_text=_("ID of the tag to assign"),
    )

    def validate_tag_id(self, value: int) -> int:
        if not Tag.objects.filter(id=value, active=True).exists():
            raise serializers.ValidationError(
                _("Tag with this ID does not exist or is not active."),
                code="tag_not_found",
            )
        return value

    def validate(self, attrs):
        # ``TaggedItem.clean``'s rule; a partial update may name only one
        # of the pair, so judge the pair the row will hold. The content
        # type's own choices come from the field's ``limit_choices_to``.
        content_type = attrs.get(
            "content_type", getattr(self.instance, "content_type", None)
        )
        object_id = attrs.get(
            "object_id", getattr(self.instance, "object_id", None)
        )
        if not content_object_exists(content_type, object_id):
            raise serializers.ValidationError(
                {"object_id": CONTENT_OBJECT_NOT_FOUND_MESSAGE},
                code=CONTENT_OBJECT_NOT_FOUND,
            )
        return attrs

    def create(self, validated_data):
        tag_id = validated_data.pop("tag_id")
        tag = Tag.objects.get(id=tag_id)
        validated_data["tag"] = tag
        return super().create(validated_data)

    class Meta:
        model = TaggedItem
        fields = (
            "tag_id",
            "content_type",
            "object_id",
        )
