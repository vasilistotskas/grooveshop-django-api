import factory

from devtools.factories import ModelFactory
from product.models.manufacturer import Manufacturer


class ManufacturerFactory(ModelFactory[Manufacturer]):
    """A manufacturer established in the European Union; ``outside_eu=True``
    gives one with a responsible person, ``store=True`` the store itself."""

    name = factory.Sequence(lambda n: f"Manufacturer {n}")
    postal_address = "Industriestr. 1\n10115 Berlin, Germany"
    email = factory.Sequence(lambda n: f"contact{n}@manufacturer.test")
    established_in_eu = True

    class Meta:
        model = Manufacturer

    class Params:
        outside_eu = factory.Trait(
            postal_address="1 Factory Road\nShenzhen 518000, China",
            established_in_eu=False,
            responsible_name=factory.Sequence(lambda n: f"Importer {n}"),
            responsible_postal_address="Peiraios 1\n10552 Athens, Greece",
            responsible_email="safety@importer.test",
        )
        store = factory.Trait(
            is_store=True,
            name="",
            postal_address="",
            email="",
            established_in_eu=False,
        )
