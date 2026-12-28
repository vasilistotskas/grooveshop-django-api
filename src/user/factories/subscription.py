import factory
from django.conf import settings
from django.db import IntegrityError
from factory import fuzzy
from faker import Faker

from core.utils.translations import parler_options
from devtools.factories import ModelFactory
from user.models.subscription import SubscriptionTopic, UserSubscription

fake = Faker()


class SubscriptionTopicFactory(ModelFactory[SubscriptionTopic]):
    class Meta:
        model = SubscriptionTopic
        django_get_or_create = ("slug",)
        skip_postgeneration_save = True

    # A sequence, not ``fake.slug()``: ``django_get_or_create`` is on the
    # slug, so two random slugs that collided handed back the SAME row and a
    # test asking for N distinct topics got fewer.
    slug = factory.Sequence(lambda n: f"topic-{n}")
    category = fuzzy.FuzzyChoice(
        SubscriptionTopic.TopicCategory.choices, getter=lambda x: x[0]
    )
    is_active = True
    is_default = False
    requires_confirmation = False

    @factory.post_generation
    def set_translations(obj: SubscriptionTopic, create, extracted, **kwargs):
        if kwargs.get("set_translations") is False or extracted is False:
            return

        if not create:
            return

        available_languages = [
            lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
        ]

        name_text = fake.catch_phrase()
        description_text = fake.text(max_nb_chars=200)

        translation_model = parler_options(obj).root_model
        for lang_code in available_languages:
            try:
                translation_model.objects.update_or_create(
                    master=obj,
                    language_code=lang_code,
                    defaults={
                        "name": name_text,
                        "description": description_text,
                    },
                )
            except IntegrityError:
                translation_model.objects.filter(
                    master=obj, language_code=lang_code
                ).update(
                    name=name_text,
                    description=description_text,
                )


class UserSubscriptionFactory(ModelFactory[UserSubscription]):
    class Meta:
        model = UserSubscription

    user = factory.SubFactory("user.factories.UserAccountFactory")
    topic = factory.SubFactory(SubscriptionTopicFactory)
    status = UserSubscription.SubscriptionStatus.ACTIVE
    confirmation_token = factory.LazyAttribute(lambda _: fake.uuid4())
    metadata = factory.LazyFunction(dict)

    @classmethod
    def _create(cls, model_class, **kwargs):
        # Only account subscriptions are unique by user and topic.
        # Guests on the same topic have distinct mailboxes.
        if kwargs["user"] is None:
            return super()._create(model_class, **kwargs)
        subscription, _ = model_class.objects.get_or_create(
            user=kwargs.pop("user"), topic=kwargs.pop("topic"), defaults=kwargs
        )
        return subscription
