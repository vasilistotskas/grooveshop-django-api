"""Keep both columns for the release still serving during the rollout.

Migration 0155 drops the columns and the index on is_deleted once this
release serves.

Two ``order.delete_order`` permission rows outlive this migration:

- the public schema's, which the router never lets it reach (``order`` is a
  TENANT_APPS app only, while ``auth`` is shared too), so the platform's
  Groups page still offers it;
- a store's, after a rollback: the previous release's ``post_migrate``
  creates it again, and applying this migration does not happen twice.

Both are harmless: nothing asks for the permission
(``OrderAdmin.has_delete_permission`` answers no on its own, and orders refuse
``delete()``).
"""

from django.db import migrations, models


def check_orders(apps, schema_editor):
    Order = apps.get_model("order", "Order")
    connection = schema_editor.connection
    if Order._base_manager.using(connection.alias).filter(is_deleted=True).exists():
        raise RuntimeError(
            f"Cannot retire order soft deletion in schema {connection.schema_name}. "
            "Review the soft-deleted orders before migrating or they will become visible."
        )


def remove_delete_permission(apps, schema_editor):
    Permission = apps.get_model("auth", "Permission")
    Permission.objects.using(schema_editor.connection.alias).filter(
        content_type__app_label="order",
        content_type__model="order",
        codename="delete_order",
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0153_a_canceled_receipt_is_replaced"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(check_orders, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="order",
            name="is_deleted",
            field=models.BooleanField(
                db_index=True, default=False, db_default=False,
                verbose_name="Is Deleted",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="order", name="deleted_at"),
                migrations.RemoveField(model_name="order", name="is_deleted"),
            ],
        ),
        migrations.AlterModelOptions(
            name="order",
            options={
                "default_permissions": ("add", "change", "view"),
                "ordering": ["-created_at"],
                "permissions": [
                    ("view_turnover_report", "Can view the monthly turnover report"),
                    ("view_profit_report", "Can view the profit report"),
                ],
                "verbose_name": "Order",
                "verbose_name_plural": "Orders",
            },
        ),
        migrations.RunPython(remove_delete_permission, migrations.RunPython.noop),
    ]
