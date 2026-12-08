"""Find the factories ``seed_all`` runs: those defined in an app's
``factories`` module or package, filtered by the command's options."""

import importlib
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any

from django.apps import AppConfig, apps
from django.core.management.base import CommandError

from devtools.factories import (
    TranslationUtilities,
)
from devtools.utils.dependencies import (
    F,
)
from devtools.utils.seed_options import SeedingOptions

logger = logging.getLogger(__name__)


class FactoryDiscovery:
    """Handles factory discovery and filtering"""

    def __init__(self, stdout, style):
        self.stdout = stdout
        self.style = style

    def discover_factories(self, options: SeedingOptions) -> list[type[F]]:
        """Discover all factories matching the given options"""
        self.stdout.write(self.style.NOTICE("[*] Discovering factories..."))

        all_factories = []
        discovery_stats = defaultdict(int)

        target_apps = self._get_target_apps(options)

        for app_config in apps.get_app_configs():
            if app_config.name not in target_apps:
                continue

            app_factories = self._discover_app_factories(app_config)
            filtered_factories = self._filter_factories(app_factories, options)

            all_factories.extend(filtered_factories)
            discovery_stats[app_config.name] = len(filtered_factories)

            if filtered_factories:
                self.stdout.write(
                    f"  [+] {app_config.name:<15}: {len(filtered_factories):>3} factories"
                )

        self.stdout.write(
            f"\n[OK] Discovered {len(all_factories)} factories across {len(discovery_stats)} apps\n"
        )

        return all_factories

    def _get_target_apps(self, options: SeedingOptions) -> set[str]:
        """Get the set of apps to process"""
        all_apps = {app.name for app in apps.get_app_configs()}

        if options.apps:
            target_apps = set(options.apps.split(","))
            invalid_apps = target_apps - all_apps
            if invalid_apps:
                raise CommandError(f"Invalid apps: {invalid_apps}")
            return target_apps

        target_apps = all_apps.copy()

        if options.exclude_apps:
            exclude_apps = set(options.exclude_apps.split(","))
            target_apps -= exclude_apps

        return target_apps

    def _discover_app_factories(self, app_config: AppConfig) -> list[type[F]]:
        """Discover factories in a specific app"""
        factories = []
        app_path = Path(app_config.path)

        factories_file = app_path / "factories.py"
        if factories_file.exists():
            module_name = f"{app_config.name}.factories"
            factories.extend(self._extract_factories_from_module(module_name))

        factories_dir = app_path / "factories"
        if factories_dir.exists() and factories_dir.is_dir():
            for factory_file in factories_dir.glob("*.py"):
                if factory_file.name == "__init__.py":
                    continue

                module_name = f"{app_config.name}.factories.{factory_file.stem}"
                factories.extend(
                    self._extract_factories_from_module(module_name)
                )

        return factories

    def _extract_factories_from_module(self, module_name: str) -> list[type[F]]:
        """Extract factory classes from a module"""
        try:
            module = importlib.import_module(module_name)
            factories = []

            # A factory imported from another app's module (country's
            # factories create regions) belongs to that app: counting it
            # here would seed it for an app the operator did not select.
            for attr_name in dir(module):
                attr = getattr(module, attr_name)
                if (
                    self._is_valid_factory(attr)
                    and attr.__module__ == module_name
                ):
                    factories.append(attr)

            return factories

        except ImportError as e:
            logger.warning(f"Could not import {module_name}: {e}")
            return []

    def _is_valid_factory(self, attr: Any) -> bool:
        """Check if an attribute is a valid factory class"""
        return (
            hasattr(attr, "_meta")
            and hasattr(attr._meta, "model")
            and attr._meta.model is not None
            and "Factory" in attr.__name__
            and not TranslationUtilities.is_translation_factory(attr)
        )

    def _filter_factories(
        self, factories: list[type[F]], options: SeedingOptions
    ) -> list[type[F]]:
        """Filter factories based on options"""
        if not options.models and not options.exclude_models:
            return factories

        filtered = []

        for factory_class in factories:
            model_name = factory_class._meta.model.__name__

            if options.models:
                target_models = set(options.models.split(","))
                if model_name not in target_models:
                    continue

            if options.exclude_models:
                exclude_models = set(options.exclude_models.split(","))
                if model_name in exclude_models:
                    continue

            filtered.append(factory_class)

        return filtered
