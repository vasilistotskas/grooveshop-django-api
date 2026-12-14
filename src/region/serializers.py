from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended
from country.models import Country
from region.models import Region


@extend_schema_field(generate_schema_multi_lang(Region))
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    pass


class RegionSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[Region]
):
    translations = TranslatedFieldsFieldExtend(shared_model=Region)
    country = PrimaryKeyRelatedField(queryset=Country.objects.all())

    class Meta:
        model = Region
        fields = (
            "translations",
            "alpha",
            "country",
            "postcode_prefixes",
            "sort_order",
            "created_at",
            "updated_at",
            "uuid",
        )
        read_only_fields = (
            "postcode_prefixes",
            "sort_order",
            "created_at",
            "updated_at",
            "uuid",
        )


class RegionDetailSerializer(RegionSerializer):
    class Meta(RegionSerializer.Meta):
        fields = (*RegionSerializer.Meta.fields,)


class RegionWriteSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[Region]
):
    translations = TranslatedFieldsFieldExtend(shared_model=Region)
    country = PrimaryKeyRelatedField(queryset=Country.objects.all())

    def validate_alpha(self, value: str) -> str:
        if value and len(value) > 10:
            raise serializers.ValidationError(
                _("Region alpha code should be 10 characters or less."),
                code="alpha_too_long",
            )
        return value.upper() if value else value

    def validate(self, attrs):
        country = attrs.get("country")
        alpha = attrs.get("alpha")

        if country and alpha:
            existing = Region.objects.filter(country=country, alpha=alpha)
            if self.instance:
                existing = existing.exclude(pk=self.instance.pk)

            if existing.exists():
                raise serializers.ValidationError(
                    _(
                        "Region with alpha '{alpha}' already exists for {country_alpha_2}"
                    ).format(
                        alpha=alpha,
                        country_alpha_2=country.alpha_2,
                    ),
                    code="region_exists",
                )

        return attrs

    class Meta:
        model = Region
        fields = (
            "translations",
            "alpha",
            "country",
            "sort_order",
        )
        read_only_fields = ("sort_order",)
