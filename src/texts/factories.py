import factory

from devtools.factories import ModelFactory
from texts.models import TextOverride, TextSurface


class TextOverrideFactory(ModelFactory[TextOverride]):
    surface = TextSurface.STOREFRONT
    namespace = "components/Chrome/Footer"
    key = factory.Sequence(lambda n: f"label_{n}")
    language = "en"
    value = factory.Faker("sentence")

    class Meta:
        model = TextOverride
