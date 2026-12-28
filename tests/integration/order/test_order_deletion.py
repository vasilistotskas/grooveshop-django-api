import pytest
from django.utils.translation import override

from order.exceptions import OrderServiceError
from order.factories.order import OrderFactory
from order.models.order import Order


@pytest.mark.django_db
@pytest.mark.parametrize("bulk", [False, True])
def test_orders_are_tax_records(bulk):
    order = OrderFactory(num_order_items=0)
    target = Order.objects.filter(pk=order.pk) if bulk else order
    with override("en"), pytest.raises(OrderServiceError) as error:
        target.delete()
    assert str(error.value) == "An order is a tax record and cannot be deleted."
    assert Order.objects.filter(pk=order.pk).exists()
