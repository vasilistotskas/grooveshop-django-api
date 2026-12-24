"""Fixtures of the gift card integration tests."""

import pytest
from extra_settings.models import Setting

from tests.utils.gift_card_story import STORE
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)


@pytest.fixture
def money_store(settings):
    """An English store with gift cards, whose mail goes to ``STORE``."""
    settings.NUXT_BASE_URL = "https://shop.example"
    previous = bind_store_tenant(
        store_tenant(
            "money_store",
            contact_email=STORE,
            owner_email=STORE,
            gift_cards_enabled=True,
            default_locale="en",
            available_locales=["en"],
        )
    )
    Setting.objects.update_or_create(
        name="GIFT_CARDS_ENABLED",
        defaults={"value_type": Setting.TYPE_BOOL, "value_bool": True},
    )
    yield
    unbind_store_tenant(previous)
