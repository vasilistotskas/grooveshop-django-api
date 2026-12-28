from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase

from order.models.order import Order
from tests.utils.migrations import migrate_to

BEFORE = ("order", "0153_a_canceled_receipt_is_replaced")
AFTER = ("order", "0154_retire_order_soft_delete")


class TestRetireOrderSoftDelete(TestCase):
    def test_a_hidden_order_stops_the_migration(self):
        old = migrate_to(BEFORE).get_model("order", "Order")
        old.objects.create(is_deleted=True)
        connection.check_constraints()

        with self.assertRaises(RuntimeError) as error:
            migrate_to(AFTER)

        self.assertEqual(
            str(error.exception),
            f"Cannot retire order soft deletion in schema {connection.schema_name}. "
            "Review the soft-deleted orders before migrating or they will become visible.",
        )

    def test_both_releases_can_write_and_the_permission_is_retired(self):
        old = migrate_to(BEFORE).get_model("order", "Order")
        content_type = ContentType.objects.get_for_model(Order)
        permissions = Permission.objects.filter(content_type=content_type)
        Permission.objects.get_or_create(
            content_type=content_type,
            codename="delete_order",
            defaults={"name": "Can delete order"},
        )
        new = migrate_to(AFTER).get_model("order", "Order")

        self.assertEqual(
            new._meta.default_permissions, ("add", "change", "view")
        )
        self.assertFalse(permissions.filter(codename="delete_order").exists())
        self.assertTrue(permissions.filter(codename="change_order").exists())
        self.assertFalse(
            {"is_deleted", "deleted_at"} & {f.name for f in new._meta.fields}
        )
        pk = new.objects.create().pk
        self.assertEqual(
            old.objects.values_list("is_deleted", "deleted_at").get(pk=pk),
            (False, None),
        )
        previous = old.objects.create()
        self.assertEqual(new.objects.get(pk=previous.pk).pk, previous.pk)
