import factory
from django.apps import apps
from django.conf import settings
from faker import Faker
from parler.models import TranslatedFieldsModel

from devtools.factories import CustomDjangoModelFactory, ModelFactory
from product.models.category import ProductCategory

fake = Faker()

available_languages = [
    lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
]


class ProductCategoryTranslationFactory(ModelFactory[TranslatedFieldsModel]):
    language_code = factory.Iterator(available_languages)
    name = factory.Faker(
        "random_element",
        elements=[
            "Electronics",
            "Clothing",
            "Home & Garden",
            "Books",
            "Sports & Outdoors",
            "Toys & Games",
            "Beauty & Personal Care",
            "Health & Wellness",
            "Food & Beverages",
            "Office Supplies",
            "Pet Supplies",
            "Automotive",
            "Tools & Hardware",
            "Jewelry",
            "Arts & Crafts",
            "Baby & Kids",
            "Music & Instruments",
            "Movies & TV",
            "Video Games",
            "Kitchen & Dining",
            "Furniture",
            "Bedding & Bath",
            "Shoes",
            "Watches",
            "Bags & Luggage",
            "Party Supplies",
            "Gifts",
            "Seasonal",
        ],
    )
    description = factory.Faker("text", max_nb_chars=300)

    class Meta:
        model = apps.get_model("product", "ProductCategoryTranslation")


class ProductCategoryFactory(CustomDjangoModelFactory[ProductCategory]):
    unique_model_fields = [
        ("slug", lambda: fake.slug()),
    ]

    parent = None

    class Meta:
        model = ProductCategory
        django_get_or_create = ("slug",)
        skip_postgeneration_save = True

    @factory.post_generation
    def translations(self, create, extracted, **kwargs):
        if extracted is not None:
            if hasattr(self, "translations"):
                self.translations.all().delete()

            translations = extracted
            for translation in translations:
                translation.master = self
                translation.save()
            return

        if hasattr(self, "translations"):
            existing_translations = self.translations.all()
            needs_translations = not existing_translations.exists() or all(
                not t.name and not t.description for t in existing_translations
            )

            if needs_translations:
                existing_translations.delete()

                for lang in available_languages:
                    ProductCategoryTranslationFactory.create(
                        language_code=lang, master=self
                    )
