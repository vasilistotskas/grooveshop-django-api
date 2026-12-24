import factory

from devtools.factories import ModelFactory
from vat.models import Vat


class VatFactory(ModelFactory[Vat]):
    value = factory.Faker(
        "random_element",
        elements=[0, 5, 6, 7, 8, 10, 13, 15, 19, 20, 21, 23, 24, 25, 27],
    )

    class Meta:
        model = Vat
        django_get_or_create = ("value",)
