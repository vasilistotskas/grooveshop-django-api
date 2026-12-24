from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from rest_framework import serializers

from blog.enum import BlogQuizReason
from blog.models.quiz import BlogQuizQuestion
from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended


@extend_schema_field(generate_schema_multi_lang(BlogQuizQuestion))
class QuizTranslationsField(TranslatedFieldExtended):
    pass


class BlogQuizQuestionSerializer(
    TranslatableModelSerializer,
    serializers.ModelSerializer[BlogQuizQuestion],
):
    """One question, its right answer included: everyone may answer, and
    the reward is for finishing. An option left empty is not one."""

    translations = QuizTranslationsField(shared_model=BlogQuizQuestion)

    class Meta:
        model = BlogQuizQuestion
        fields = ("id", "correct_option", "translations")
        read_only_fields = fields


class BlogQuizRewardSerializer(serializers.Serializer):
    """What finishing the quiz paid: ``reason`` says why it paid nothing."""

    points = serializers.IntegerField()
    reason = serializers.ChoiceField(
        choices=BlogQuizReason.choices, allow_null=True
    )
