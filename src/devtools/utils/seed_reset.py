"""``seed_all --reset`` and ``--reset-apps``: delete rows for good.

``--reset`` deletes the rows of every model that is not a system model,
in foreign-key dependency order; ``--reset-apps`` deletes those of the
named apps' models in the order the app config lists them. Either refuses,
before deleting anything, a store with orders ``devtools.demo_orders`` may
not remove."""

from collections import defaultdict, deque

from django import db
from django.apps import AppConfig, apps
from django.core.management.base import CommandError
from django.db import (
    models,
    transaction,
)
from django.db.models import Model

from devtools import demo_orders
from order.models.order import Order


def _reset_rows(model: type[Model]) -> int:
    count = model._base_manager.count()
    if not count:
        return 0
    if model is Order:
        demo_orders.delete_demo_orders(Order.objects.all())
    else:
        # A soft-delete model's own queryset would only mark its rows.
        model._base_manager.all().delete()
    return count


class ResetManager:
    """Handles data reset operations"""

    def __init__(self, stdout, style):
        self.stdout = stdout
        self.style = style

    def _refuse_a_stores_own_orders(self) -> None:
        """Refuse first: a reset that stops at the orders has already
        emptied the apps before them."""
        if demo_orders.has_orders_to_keep(Order.objects.all()):
            raise CommandError(
                f"Store {db.connection.schema_name!r} is not a demo store "
                "(its is_demo setting is off) and has orders of its own, "
                "which are tax records; nothing was deleted. Reset a demo "
                "store instead, or, if this one takes no real orders, turn on "
                "is_demo (Demo Store) on its page in the platform admin and "
                "run the reset again."
            )

    def reset_all_data(self) -> None:
        """Reset all seeded data with dependency-aware deletion order"""
        self._refuse_a_stores_own_orders()
        self.stdout.write(
            self.style.WARNING(
                "WARNING: This will delete ALL data. Are you sure? (yes/no): "
            )
        )

        if input().lower() != "yes":
            self.stdout.write("Reset cancelled.")
            return

        with transaction.atomic():
            models_to_reset = self._get_deletion_order()

            for model in models_to_reset:
                if self._should_reset_model(model):
                    count = _reset_rows(model)
                    if count:
                        self.stdout.write(
                            f"  Deleted {count} {model.__name__} records"
                        )

    def reset_apps_data(self, app_names: list[str]) -> None:
        """Reset data for specific apps"""
        self._refuse_a_stores_own_orders()
        for app_name in app_names:
            try:
                app_config = apps.get_app_config(app_name)
                self._reset_app_models(app_config)
            except LookupError:
                self.stdout.write(
                    self.style.ERROR(f"App '{app_name}' not found")
                )

    def _reset_app_models(self, app_config: AppConfig) -> None:
        """Reset all models in an app"""
        with transaction.atomic():
            for model in app_config.get_models():
                if self._should_reset_model(model):
                    count = _reset_rows(model)
                    self.stdout.write(
                        f"  Deleted {count} {model.__name__} records from {app_config.name}"
                    )

    def _get_deletion_order(self) -> list[type[Model]]:
        all_models = [
            model
            for model in apps.get_models()
            if self._should_reset_model(model)
        ]

        model_dependencies = defaultdict(set)
        model_dependents = defaultdict(set)

        for model in all_models:
            for field in model._meta.get_fields():
                if isinstance(field, models.ForeignKey | models.OneToOneField):
                    related_model = field.related_model
                    if related_model in all_models and related_model != model:
                        model_dependencies[model].add(related_model)
                        model_dependents[related_model].add(model)

        deletion_order = []
        in_degree = {
            model: len(model_dependencies[model]) for model in all_models
        }
        queue = deque([model for model in all_models if in_degree[model] == 0])

        while queue:
            model = queue.popleft()
            deletion_order.append(model)

            for dependent in model_dependents[model]:
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    queue.append(dependent)

        return list(reversed(deletion_order))

    def _should_reset_model(self, model: type[Model]) -> bool:
        """Determine if a model should be reset"""
        system_apps = {
            "admin",
            "auth",
            "sessions",
            "sites",
            "contenttypes",
            "authtoken",
            "account",
            "socialaccount",
            "mfa",
            "usersessions",
            "extra_settings",
            "knox",
        }
        return not (
            model._meta.app_label in system_apps
            or model.__name__.endswith("Translation")
        )
