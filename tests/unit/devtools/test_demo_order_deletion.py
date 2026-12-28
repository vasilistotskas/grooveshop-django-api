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
    order = OrderFactory(num_order_items=0)
    with pytest.raises(OrderServiceError):
        demo_orders.delete_demo_orders(Order.objects.filter(pk=order.pk))
    assert Order.objects.filter(pk=order.pk).exists()
