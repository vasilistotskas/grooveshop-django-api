import factory
from django.apps import apps
from django.conf import settings
from parler.models import TranslatedFieldsModel

from blog.models.series import BlogSeries
from devtools.factories import CustomDjangoModelFactory, ModelFactory

available_languages = [
    lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
]


class BlogSeriesTranslationFactory(ModelFactory[TranslatedFieldsModel]):
    language_code = factory.Iterator(available_languages)
    name = factory.Faker("sentence", nb_words=3)
    master = factory.SubFactory("blog.factories.series.BlogSeriesFactory")

    class Meta:
        model = apps.get_model("blog", "BlogSeriesTranslation")
        django_get_or_create = ("language_code", "master")


class BlogSeriesFactory(CustomDjangoModelFactory[BlogSeries]):
    auto_translations = False

    class Meta:
        model = BlogSeries
        skip_postgeneration_save = True

    @factory.post_generation
    def translations(self, create, extracted, **kwargs):
        if not create:
            return

        translations = extracted or [
            BlogSeriesTranslationFactory(language_code=lang, master=self)
            for lang in available_languages
        ]

        for translation in translations:
            translation.master = self
            translation.save()
