import importlib

import factory
from django.apps import apps

from devtools.factories import CustomDjangoModelFactory
from product.factories.attribute_value import AttributeValueFactory
from product.models.attribute_value import AttributeValue
from product.models.product_attribute import ProductAttribute


def get_or_create_product():
    """Get or create a product for the product attribute."""
    if apps.get_model("product", "Product").objects.exists():
        return (
            apps.get_model("product", "Product").objects.order_by("?").first()
        )
    else:
        product_factory_module = importlib.import_module(
            "product.factories.product"
        )
        product_factory_class = product_factory_module.ProductFactory
        return product_factory_class.create()


def get_or_create_attribute_value(product):
    """An attribute value ``product`` does not have yet (a product has each
    value once), a new one when it has them all."""
    free = AttributeValue.objects.exclude(product_attributes__product=product)
    return free.order_by("?").first() or AttributeValueFactory()


class ProductAttributeFactory(CustomDjangoModelFactory[ProductAttribute]):
    product = factory.LazyFunction(get_or_create_product)
    attribute_value = factory.LazyAttribute(
        lambda o: get_or_create_attribute_value(o.product)
    )

    class Meta:
        model = ProductAttribute
