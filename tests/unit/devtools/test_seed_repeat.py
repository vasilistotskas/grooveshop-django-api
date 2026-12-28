"""Factory sequences restart on each seed_all run. Shared rows survive."""

import pytest

from country.factories import _RESERVED_ALPHA_2
from country.models import Country
from product.factories.attribute_value import AttributeValueFactory
from product.factories.product import ProductFactory
from product.factories.product_attribute import ProductAttributeFactory
from product.models.product_attribute import ProductAttribute
from releases.factories import ReleaseFactory, WhatsNewEntryFactory
from shipping.factories import ShippingRateFactory, ShippingZoneFactory
from user.factories.account import UserAccountFactory
from user.factories.subscription import UserSubscriptionFactory


@pytest.mark.django_db
def test_repeated_release():
    release = ReleaseFactory()
    assert ReleaseFactory(tag=release.tag).pk == release.pk


@pytest.mark.django_db
def test_repeated_entry():
    entry = WhatsNewEntryFactory()
    entry.set_current_language("en")
    entry.title = "Edited title"
    entry.save()
    assert (
        WhatsNewEntryFactory(entry_id=entry.entry_id, release=entry.release).pk
        == entry.pk
    )
    entry.refresh_from_db()
    assert entry.safe_translation_getter("title", language_code="en") == (
        "Edited title"
    )


@pytest.mark.django_db
def test_repeated_subscription():
    subscription = UserSubscriptionFactory(user=UserAccountFactory(image=None))
    assert (
        UserSubscriptionFactory(
            user=subscription.user, topic=subscription.topic
        ).pk
        == subscription.pk
    )


@pytest.mark.django_db
def test_a_zone_needs_no_new_country_code():
    """Countries outlive a reset, and the codes no country has are few."""
    for code in _RESERVED_ALPHA_2:
        Country.objects.get_or_create(
            alpha_2=code, defaults={"alpha_3": f"X{code}"}
        )

    zones = [ShippingZoneFactory() for _ in range(3)]

    assert len({zone.country_id for zone in zones}) == 3


@pytest.mark.django_db
def test_a_rate_without_a_destination_takes_a_zone_of_the_store():
    zone = ShippingZoneFactory()
    type(zone).objects.exclude(pk=zone.pk).delete()

    assert ShippingRateFactory().zone == zone


@pytest.mark.django_db
def test_a_product_gets_each_attribute_value_once():
    product = ProductFactory(num_images=0, num_reviews=0)
    ProductAttribute.objects.all().delete()
    AttributeValueFactory.create_batch(2)

    # One more than there are values.
    rows = [ProductAttributeFactory(product=product) for _ in range(3)]

    assert len({row.attribute_value_id for row in rows}) == 3
