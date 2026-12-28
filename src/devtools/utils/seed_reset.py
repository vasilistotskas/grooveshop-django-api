"""``seed_all --reset`` and ``--reset-apps``: delete rows for good.

A reset empties apps that are this project's own and live only in store
schemas (``tenant.app_labels.own_store_app_labels``): a store's accounts,
their sign-in rows and the tables all stores share stay. Every refusal
comes before the first delete, and the deletes are one transaction: the
public schema, an app that may not be reset, orders ``devtools.demo_orders``
may not remove, and rows of an app not named that hold on to one that is.
"""

from collections.abc import Iterable
from graphlib import TopologicalSorter

from django import db
from django.apps import apps
from django.core.management.base import CommandError
from django.db import models, transaction
from django.db.models import Model
from django_tenants import utils as tenant_utils

from devtools import demo_orders
from loyalty.models.transaction import PointsTransaction
from order.models.order import Order
from shipping.interfaces import shipment_relations
from tenant.app_labels import own_store_app_labels
from user.models.account import UserAccount


def parse_app_names(value: str) -> list[str]:
    """The app labels of a comma-separated ``--reset-apps``."""
    names = [name.strip() for name in value.split(",")]
    if "" in names:
        raise CommandError(
            f"--reset-apps {value!r} has an empty app name. "
            "Give app labels separated by commas, such as tag,vat."
        )
    return names


def _shipment_models() -> set[type[Model]]:
    """Every carrier's shipment model. Its rows go with their order: deleted
    on their own, one with a live voucher is refused
    (``shipping.signals.refuse_deleting_a_live_shipment``)."""
    return {
        model
        for relation in shipment_relations()
        if (model := Order._meta.get_field(relation).related_model)
        and not isinstance(model, str)
    }


def _foreign_keys(model: type[Model]) -> list[models.ForeignKey]:
    return [
        field
        for field in model._meta.concrete_fields
        if isinstance(field, models.ForeignKey)
    ]


def _reset_rows(model: type[Model]) -> int:
    count = model._base_manager.count()
    if model is Order:
        demo_orders.delete_demo_orders(Order.objects.all())
    else:
        # A soft-delete model's own queryset would only mark its rows.
        model._base_manager.all().delete()
    if model is PointsTransaction:
        # The accounts stay, and their XP is the sum of these rows.
        UserAccount.objects.filter(total_xp__gt=0).update(total_xp=0)
    return count


class ResetManager:
    """Handles data reset operations"""

    def __init__(self, stdout, style):
        self.stdout = stdout
        self.style = style
        self.store_apps = own_store_app_labels()

    def check_all(self) -> None:
        """Raise ``CommandError`` where ``--reset`` may not run."""
        self._refuse_the_public_schema()
        self._refuse_a_stores_own_orders()

    def check_apps(self, app_names: Iterable[str]) -> None:
        """Raise ``CommandError`` where ``--reset-apps`` may not run."""
        self._refuse_the_public_schema()
        installed = {config.label for config in apps.get_app_configs()}
        for name in app_names:
            if name not in installed:
                raise CommandError(f"Cannot reset app {name!r}: no such app.")
            if name not in self.store_apps:
                raise CommandError(
                    f"Cannot reset app {name!r}: only this project's own "
                    "apps that live in store schemas alone can be reset."
                )
        self._refuse_a_stores_own_orders()
        self._refuse_rows_held_by_other_apps(set(app_names))

    def _refuse_the_public_schema(self) -> None:
        if db.connection.schema_name == tenant_utils.get_public_schema_name():
            raise CommandError(
                "Cannot reset the public schema. Pass --schema with a store name."
            )

    def _refuse_a_stores_own_orders(self) -> None:
        if demo_orders.has_orders_to_keep(Order.objects.all()):
            raise CommandError(
                f"Store {db.connection.schema_name!r} is not a demo store "
                "(its is_demo setting is off) and has orders of its own, "
                "which are tax records; nothing was deleted. Reset a demo "
                "store instead, or, if this one takes no real orders, turn on "
                "is_demo (Demo Store) on its page in the platform admin and "
                "run the reset again."
            )

    def _refuse_rows_held_by_other_apps(self, app_names: set[str]) -> None:
        """Name every app the reset also needs, those the added ones need
        included."""
        needed = set(app_names)
        while added := self._apps_holding_rows_of(needed) - needed:
            needed |= added
        if missing := needed - app_names:
            raise CommandError(
                f"Cannot reset {', '.join(sorted(app_names))} without "
                f"{', '.join(sorted(missing))}, whose rows depend on theirs; "
                "nothing was deleted. Run it with --reset-apps "
                f"{','.join(sorted(needed))}."
            )

    def _apps_holding_rows_of(self, app_names: set[str]) -> set[str]:
        """The apps with rows that keep a row of ``app_names`` from being
        deleted, and ``order`` where one of them holds shipments."""
        holding = {
            model._meta.app_label
            for model in apps.get_models()
            for field in _foreign_keys(model)
            if field.related_model._meta.app_label in app_names
            and field.remote_field.on_delete
            in (models.PROTECT, models.RESTRICT)
            and model._base_manager.filter(
                **{f"{field.name}__isnull": False}
            ).exists()
        }
        if any(
            model._meta.app_label in app_names and model._base_manager.exists()
            for model in _shipment_models()
        ):
            holding.add(Order._meta.app_label)
        return holding

    def reset_all_data(self) -> bool:
        """Empty every app a reset may touch; ``False`` when the operator
        does not confirm."""
        self.check_all()
        self.stdout.write(
            self.style.WARNING(
                "Delete the data of all the store's own apps? (yes/no): "
            )
        )

        if input().lower() != "yes":
            self.stdout.write("Reset cancelled.")
            return False

        self._delete_rows(self.store_apps)
        return True

    def reset_apps_data(self, app_names: Iterable[str]) -> None:
        """Empty the named apps."""
        self.check_apps(app_names)
        self._delete_rows(set(app_names))

    @transaction.atomic
    def _delete_rows(self, app_names: set[str]) -> None:
        for model in self._get_deletion_order(app_names):
            if count := _reset_rows(model):
                self.stdout.write(
                    f"  Deleted {count} {model.__name__} records "
                    f"from {model._meta.app_label}"
                )

    def _get_deletion_order(self, app_names: set[str]) -> list[type[Model]]:
        """The models to empty, each before those its foreign keys name.

        A model's history comes after it, because a delete writes a last
        history row. Its foreign keys count for nothing here: they have no
        constraint in the database.
        """
        targets = [
            model
            for model in apps.get_models()
            if self._should_reset_model(model, app_names)
        ]
        shipments = _shipment_models() if Order in targets else set()

        def emptied_with(model: type[Model]) -> type[Model]:
            return Order if model in shipments else model

        order = TopologicalSorter({emptied_with(m): set() for m in targets})
        for model in targets:
            before = emptied_with(model)
            for field in _foreign_keys(model):
                after = emptied_with(field.related_model)
                if (
                    field.remote_field.on_delete is not models.DO_NOTHING
                    and after in targets
                    and after is not before
                ):
                    order.add(after, before)
            tracked = getattr(model, "instance_type", None)
            if tracked in targets:
                order.add(model, emptied_with(tracked))
        return list(order.static_order())

    def _should_reset_model(
        self, model: type[Model], app_names: set[str]
    ) -> bool:
        # The parent's deletion cascades to its translations.
        return model._meta.app_label in app_names and not (
            model.__name__.endswith("Translation")
        )
