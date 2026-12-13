"""Two proposals at once cannot both take an AI app's last waiting place.

``propose`` counts the app's waiting proposals and records the new one in
one transaction, under an advisory lock for that store, person and app.
Here two threads, each on its own database connection, propose at the
same moment against a limit of one, with the time between the count and
the insert widened by the action's ``current_state``: without the lock
both would read zero waiting and both would be recorded.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from django.db import connection
from django.test import override_settings

from agent.actions import proposals
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.auth_backends import AGENT_CLIENT_ATTR, AGENT_CLIENT_ID_ATTR
from tests.utils.agent_actions import declared
from tests.utils.staff import stamp_platform_identity
from user.factories.account import UserAccountFactory

#: Long enough that the second thread reaches its count while the first
#: is still between its count and its insert.
WINDOW_SECONDS = 0.5


def _slow_level_now(data: dict[str, Any]) -> dict[str, Any]:
    product = Product.objects.select_for_update().get(pk=data["product"].pk)
    time.sleep(WINDOW_SECONDS)
    return {"level": product.low_stock_threshold}


SLOW = declared(
    name="set_level_slowly", tier=Tier.B, current_state=_slow_level_now
)


@pytest.mark.django_db(transaction=True)
@override_settings(STAFF_AGENT_WAITING_PROPOSALS_LIMIT=1)
def test_two_proposals_at_once_cannot_both_take_the_last_place():
    products = [
        ProductFactory(num_images=0, num_reviews=0).pk for _ in range(2)
    ]
    person = stamp_platform_identity(UserAccountFactory(is_staff=True))
    setattr(person, AGENT_CLIENT_ATTR, "AI app")
    setattr(person, AGENT_CLIENT_ID_ATTR, "app-id")
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def attempt(product_id: int) -> None:
        try:
            serializer = SLOW.input_serializer(
                data={"product": product_id, "level": 5}
            )
            serializer.is_valid(raise_exception=True)
            barrier.wait()
            try:
                proposals.propose(person, SLOW, serializer)
            except proposals.TooManyProposals:
                outcomes.append("refused")
            else:
                outcomes.append("proposed")
        finally:
            connection.close()

    threads = [
        threading.Thread(target=attempt, args=(product,))
        for product in products
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == ["proposed", "refused"]
    assert (
        AgentChange.objects.filter(
            state=ChangeState.PROPOSED,
            staff_id=person.pk,
            agent_client_id="app-id",
        ).count()
        == 1
    )
