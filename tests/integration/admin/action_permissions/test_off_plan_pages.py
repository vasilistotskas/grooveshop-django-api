"""A page a store reads but may not change, off its plan, refuses its actions."""

from __future__ import annotations

import pytest
from django.urls import reverse

from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardFactory
from tenant.enum import TenantMembershipRole
from tests.integration.admin.action_permissions.support import (
    DIALOG,
    signed_in,
)
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import (
    switch_store_settings,
)

pytestmark = pytest.mark.django_db


class TestAReadOnlyPageRefusesItsActions:
    """Off its plan, a store reads the gift cards it still holds and
    changes none (``admin.features``). The page said so; the URL of
    "Adjust balance" did not ask."""

    @pytest.fixture
    def gift_card_store(self):
        bound = []

        def bind(*, on_the_plan: bool):
            tenant = store_tenant(
                "gift_card_actions", gift_cards_enabled=on_the_plan
            )
            bound.append(bind_store_tenant(tenant))
            switch_store_settings(GIFT_CARDS_ENABLED=True)
            return tenant

        yield bind
        for previous in reversed(bound):
            unbind_store_tenant(previous)

    @pytest.mark.parametrize(
        ("on_the_plan", "status", "adjusted"),
        [(False, 403, False), (True, 200, True)],
    )
    def test_the_owner_adjusts_a_balance_only_on_the_plan(
        self, gift_card_store, on_the_plan, status, adjusted
    ):
        tenant = gift_card_store(on_the_plan=on_the_plan)
        card = GiftCardFactory()
        owner = store_staff(tenant, role=TenantMembershipRole.OWNER)

        response = signed_in(owner).post(
            reverse("admin:giftcard_giftcard_adjust_balance", args=[card.pk]),
            DIALOG | {"amount": "-5.00", "reason": "Entered twice"},
        )

        assert response.status_code == status
        assert (
            card.transactions.filter(
                kind=GiftCardTransactionKind.ADJUST
            ).exists()
            is adjusted
        )
