from pathlib import Path

import pytest

from devtools import demo_orders
from order.exceptions import OrderServiceError
from order.factories.order import OrderFactory
from order.models.order import Order


def test_only_demo_tools_remove_orders(settings):
    def fail(error):
        raise error

    source = Path(settings.SRC_DIR)
    references = {}
    for directory, _, files in source.walk(on_error=fail):
        for name in files:
            if name.endswith(".py"):
                path = directory / name
                count = path.read_text().count("delete_demo_orders")
                if count:
                    references[str(path.relative_to(source))] = count
    assert references == {
        "devtools/demo_orders.py": 1,
        "devtools/utils/seed_reset.py": 1,
        "devtools/demo_reviews.py": 1,
        "devtools/demo_account/reset.py": 2,
    }


@pytest.mark.django_db
def test_demo_deletion_refuses_a_real_store():
    marked = OrderFactory(
        num_order_items=0, metadata={demo_orders.ORDER_MARKER: "a"}
    )
    own = OrderFactory(num_order_items=0)

    with pytest.raises(OrderServiceError):
        demo_orders.delete_demo_orders(Order.objects.all())

    assert set(Order.objects.values_list("pk", flat=True)) == {
        marked.pk,
        own.pk,
    }


@pytest.mark.django_db
def test_a_real_store_loses_the_demo_tools_own_orders():
    marked = OrderFactory(
        num_order_items=0, metadata={demo_orders.ORDER_MARKER: "a"}
    )
    own = OrderFactory(num_order_items=0)

    demo_orders.delete_demo_orders(Order.objects.filter(pk=marked.pk))

    assert list(Order.objects.values_list("pk", flat=True)) == [own.pk]
