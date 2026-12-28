"""``manage.py seed_all``: seed every model through its factory.

Discovers the factories of the selected apps, orders them by dependency
and runs each in batches, with retries and an optional profile. The
pieces live in ``devtools.utils``: ``seed_options`` (the options and a
factory's result), ``factory_discovery``, ``factory_executor`` and
``seed_reset`` (``--reset``, ``--reset-apps``).
"""

import logging
import time
import traceback
from typing import Any

from django import db
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django_tenants import utils as tenant_utils

from devtools.factories import (
    SeedingStrategyRegistry,
    TranslationUtilities,
)
from devtools.utils.dependencies import (
    F,
    FactoryOrchestrator,
)
from devtools.utils.factory_discovery import FactoryDiscovery
from devtools.utils.factory_executor import FactoryExecutor
from devtools.utils.profiler import FactoryProfiler
from devtools.utils.seed_options import (
    BATCH_SIZE,
    DEFAULT_COUNT,
    MAX_RETRY_ATTEMPTS,
    FactoryResult,
    SeedingOptions,
)
from devtools.utils.seed_reset import ResetManager
from tenant.models import Tenant

logger = logging.getLogger(__name__)

languages = [
    lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
]

languages_comma_separated = ",".join(languages)


class Command(BaseCommand):
    help = "Seed all models with their factories using intelligent dependency resolution"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.profiler = FactoryProfiler()
        self.orchestrator = FactoryOrchestrator()

        self.session_start_time: float | None = None
        self.total_created: int = 0
        self.total_errors: int = 0
        self.factory_results: dict[str, FactoryResult] = {}

    def add_arguments(self, parser):
        """Add command arguments"""
        parser.add_argument(
            "--count",
            type=int,
            default=DEFAULT_COUNT,
            help=f"Default number of records per model (default: {DEFAULT_COUNT})",
        )

        parser.add_argument(
            "--model-counts",
            type=str,
            help="Model-specific counts: 'Product=50,Order=20,User=10'",
        )

        parser.add_argument(
            "--locales",
            type=str,
            default=languages_comma_separated,
            help="Specific locales to use (comma-separated, e.g., 'en,el')",
        )

        parser.add_argument(
            "--market",
            type=str,
            choices=["global", "greece", "germany", "uk"],
            default="global",
            help="Target market for localized data generation",
        )

        parser.add_argument(
            "--batch-size",
            type=int,
            default=BATCH_SIZE,
            help=f"Batch size for bulk operations (default: {BATCH_SIZE})",
        )

        parser.add_argument(
            "--max-retries",
            type=int,
            default=MAX_RETRY_ATTEMPTS,
            help=f"Maximum retry attempts for failed operations (default: {MAX_RETRY_ATTEMPTS})",
        )

        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show execution plan without creating records",
        )

        parser.add_argument(
            "--apps",
            type=str,
            help="Only seed specific apps (comma-separated)",
        )

        parser.add_argument(
            "--exclude-apps",
            type=str,
            help="Exclude specific apps from seeding",
        )

        parser.add_argument(
            "--models",
            type=str,
            help="Only seed specific models (comma-separated)",
        )

        parser.add_argument(
            "--exclude-models",
            type=str,
            help="Exclude specific models from seeding",
        )

        parser.add_argument(
            "--show-dependencies",
            action="store_true",
            help="Show dependency analysis report",
        )

        parser.add_argument(
            "--performance-report",
            action="store_true",
            help="Generate detailed performance report",
        )

        parser.add_argument(
            "--skip-translation-validation",
            action="store_true",
            help="Skip translation completeness validation",
        )

        parser.add_argument(
            "--reset",
            action="store_true",
            help="Clear data from store-only apps before seeding",
        )

        parser.add_argument(
            "--reset-apps",
            type=str,
            help="Reset store-only apps by label (comma-separated)",
        )

        parser.add_argument(
            "--continue-on-error",
            action="store_true",
            default=True,
            help="Continue seeding even if some factories fail",
        )

        parser.add_argument(
            "--debug",
            action="store_true",
            help="Show detailed error information",
        )
        # Dev tool: seeded models are TENANT_APPS models, so multi-tenant
        # dev setups must name the target schema (omitting it seeds
        # whatever schema the connection is on — public on a bare run).
        parser.add_argument(
            "--schema",
            type=str,
            default=None,
            help="Tenant schema to seed (default: current connection context)",
        )

    def handle(self, *args, **options):
        """Main command handler"""
        schema = options.get("schema")
        if schema:
            if not Tenant.objects.filter(schema_name=schema).exists():
                raise CommandError(f"Tenant schema {schema!r} not found.")
            with tenant_utils.schema_context(schema):
                return self._handle_seed(*args, **options)

        # No --schema: seed whatever schema the connection is on. That is
        # correct on a single-tenant dev database, and a silent mistake
        # once tenants exist — everything this command writes is a
        # TENANT_APPS model, so a bare run fills the PUBLIC copies of
        # those tables — where no request is ever served from, so the
        # work is invisible. Refuse rather than guess.
        current = getattr(db.connection, "schema_name", "public")
        if current == "public":
            tenants = list(
                Tenant.objects.stores().values_list("schema_name", flat=True)[
                    :10
                ]
            )
            if tenants:
                raise CommandError(
                    "Refusing to seed the public schema: this command "
                    "writes tenant-scoped models, and the public copies "
                    "are truncated after cutover. Pass --schema with one "
                    f"of: {', '.join(sorted(tenants))}"
                )
        return self._handle_seed(*args, **options)

    def _handle_seed(self, *args, **options):
        try:
            self.session_start_time = time.time()
            seeding_options = SeedingOptions.from_dict(options)

            self._validate_options(seeding_options)

            if seeding_options.performance_report:
                self.profiler.start_session()

            self._print_header()

            factory_classes = FactoryDiscovery(
                self.stdout, self.style
            ).discover_factories(seeding_options)

            if not factory_classes:
                self.stdout.write(
                    self.style.WARNING("No factories found matching criteria")
                )
                return

            execution_context = self._build_execution_context(seeding_options)
            ordered_factories = self.orchestrator.get_execution_order(
                factory_classes, execution_context
            )

            if seeding_options.show_dependencies:
                self._show_dependency_report(ordered_factories)
                return

            if seeding_options.reset or seeding_options.reset_apps:
                self._handle_reset(seeding_options)

            if seeding_options.dry_run:
                self._show_execution_plan(ordered_factories, seeding_options)
                return

            self._execute_seeding(
                ordered_factories, seeding_options, execution_context
            )

            self._generate_final_report(seeding_options)

        except Exception as e:
            self._handle_fatal_error(e)
            raise CommandError(f"Seeding failed: {e}") from e

    def _print_header(self) -> None:
        """Print command header"""
        self.stdout.write(
            self.style.SUCCESS("Enhanced Grooveshop Seeding System v2.0")
        )
        self.stdout.write(
            self.style.NOTICE("=====================================\n")
        )

    def _validate_options(self, options: SeedingOptions) -> None:
        """Validate command options"""
        if options.reset or options.reset_apps:
            names = options.reset_apps.split(",") if options.reset_apps else []
            ResetManager(self.stdout, self.style).validate_scope(names)

        if options.apps and options.exclude_apps:
            apps_list = set(options.apps.split(","))
            exclude_list = set(options.exclude_apps.split(","))
            if apps_list & exclude_list:
                raise CommandError("Cannot include and exclude the same apps")

        if options.locales:
            available_locales = TranslationUtilities.get_available_languages()
            requested_locales = options.locales.split(",")
            invalid_locales = set(requested_locales) - set(available_locales)
            if invalid_locales:
                raise CommandError(
                    f"Invalid locales: {invalid_locales}. "
                    f"Available: {available_locales}"
                )

    def _build_execution_context(
        self, options: SeedingOptions
    ) -> dict[str, Any]:
        """Build execution context from options"""
        return {
            "market": options.market,
            "locales": options.locales.split(",") if options.locales else None,
            "batch_size": options.batch_size,
            "performance_mode": options.performance_report,
        }

    def _show_dependency_report(self, ordered_factories: list[type[F]]) -> None:
        """Show dependency analysis report"""
        self.stdout.write(self.style.NOTICE("[*] Dependency Analysis Report"))
        self.stdout.write("=" * 50)

        report = self.orchestrator.get_dependency_report()
        self.stdout.write(report)

    def _handle_reset(self, options: SeedingOptions) -> None:
        """Handle data reset; a dry run only says what it would reset"""
        if options.dry_run:
            what = "data from all store-only apps"
            if not options.reset:
                assert options.reset_apps is not None
                what = f"data for apps: {options.reset_apps.split(',')}"
            self.stdout.write(
                self.style.NOTICE(f"[*] Dry run: would reset {what}")
            )
            return

        if options.reset:
            self.stdout.write(
                self.style.WARNING(
                    "WARNING: Resetting data from all store-only apps..."
                )
            )
            ResetManager(self.stdout, self.style).reset_all_data()

        elif options.reset_apps:
            reset_apps = options.reset_apps.split(",")
            self.stdout.write(
                self.style.WARNING(
                    f"WARNING: Resetting data for apps: {reset_apps}"
                )
            )
            ResetManager(self.stdout, self.style).reset_apps_data(reset_apps)

    def _show_execution_plan(
        self, ordered_factories: list[type[F]], options: SeedingOptions
    ) -> None:
        """Show execution plan for dry run with custom seeding info"""
        self.stdout.write(self.style.NOTICE("[*] Execution Plan (Dry Run)"))
        self.stdout.write("=" * 50)

        model_counts = self._parse_model_counts(options.model_counts)
        default_count = options.count

        total_records = 0
        custom_seeding_factories = []

        for i, factory_class in enumerate(ordered_factories, 1):
            model_name = factory_class._meta.model.__name__

            if self._uses_custom_seeding(factory_class):
                custom_seeding_factories.append(factory_class)
                self.stdout.write(
                    f"{i:>3}. {factory_class.__name__:<30} -> [CUSTOM SEEDING] {model_name}"
                )

                if hasattr(factory_class, "get_seeding_description"):
                    self.stdout.write(
                        f"       {factory_class.get_seeding_description()}"
                    )
            else:
                count = model_counts.get(model_name, default_count)
                total_records += count
                self.stdout.write(
                    f"{i:>3}. {factory_class.__name__:<30} -> {count:>4} {model_name} records"
                )

        self.stdout.write(
            f"\n[*] Total standard records to create: {total_records}"
        )
        self.stdout.write(
            f"[*] Factories with custom seeding: {len(custom_seeding_factories)}"
        )

    def _execute_seeding(
        self,
        ordered_factories: list[type[F]],
        options: SeedingOptions,
        execution_context: dict[str, Any],
    ) -> None:
        """Execute the seeding process with support for custom seeding strategies"""
        self.stdout.write(self.style.NOTICE("[*] Starting seeding process..."))

        model_counts = self._parse_model_counts(options.model_counts)
        total_factories = len(ordered_factories)

        for i, factory_class in enumerate(ordered_factories, 1):
            self.stdout.write(
                f"\n[{i}/{total_factories}] Processing {factory_class.__name__}..."
            )

            try:
                if self._uses_custom_seeding(factory_class):
                    result = self._execute_custom_seeding(
                        factory_class, options, execution_context
                    )
                else:
                    result = self._process_factory(
                        factory_class, model_counts, options, execution_context
                    )

                self.total_created += result.created
                self.factory_results[factory_class.__name__] = result

                self.stdout.write(
                    self.style.SUCCESS(
                        f"  [OK] Created {result.created}/{result.requested} {result.model_name} records"
                    )
                )

            except Exception as e:
                self._handle_factory_error(factory_class, e, options)
                if not options.continue_on_error:
                    raise

    def _uses_custom_seeding(self, factory_class: type[F]) -> bool:
        """
        Check if a factory uses custom seeding.

        Checks in order:
        1. Has use_custom_seeding = True attribute
        2. Has custom_seed() method
        3. Is registered in SeedingStrategyRegistry
        """
        if (
            hasattr(factory_class, "use_custom_seeding")
            and factory_class.use_custom_seeding
        ):
            return True

        if hasattr(factory_class, "custom_seed") and callable(
            factory_class.custom_seed
        ):
            return True

        return bool(
            SeedingStrategyRegistry.has_strategy(factory_class.__name__)
        )

    def _execute_custom_seeding(
        self,
        factory_class: type[F],
        options: SeedingOptions,
        execution_context: dict[str, Any],
    ) -> FactoryResult:
        """Execute custom seeding for a factory"""
        model_name = factory_class._meta.model.__name__

        if hasattr(factory_class, "get_seeding_description"):
            description = factory_class.get_seeding_description()
            self.stdout.write(f"  [i] {description}")

        custom_kwargs = {
            "verbose": options.debug,
            "batch_size": options.batch_size,
            "execution_context": execution_context,
            **execution_context,
        }

        try:
            if hasattr(factory_class, "custom_seed"):
                seeding_result = factory_class.custom_seed(**custom_kwargs)

                result = FactoryResult(
                    factory_name=factory_class.__name__,
                    model_name=model_name,
                    created=seeding_result.created_count,
                    requested=seeding_result.total_processed,
                    errors=seeding_result.errors,
                )

                if seeding_result.skipped_count > 0:
                    self.stdout.write(
                        f"  [i] Skipped {seeding_result.skipped_count} existing records"
                    )

            else:
                strategy = SeedingStrategyRegistry.get_strategy(
                    factory_class.__name__
                )

                if strategy:
                    created_count = strategy(factory_class, **custom_kwargs)
                    result = FactoryResult(
                        factory_name=factory_class.__name__,
                        model_name=model_name,
                        created=created_count,
                        requested=created_count,
                    )
                else:
                    raise ValueError(
                        f"No custom seeding implementation found for {factory_class.__name__}"
                    )

            return result

        except Exception as e:
            self.stdout.write(
                self.style.ERROR(f"  [ERROR] Custom seeding failed: {e!s}")
            )
            raise

    def _process_factory(
        self,
        factory: type[F],
        model_counts: dict[str, int],
        options: SeedingOptions,
        execution_context: dict[str, Any],
    ) -> FactoryResult:
        """Process a single factory"""
        model_name = factory._meta.model.__name__
        count = model_counts.get(model_name, options.count)

        result = FactoryExecutor(self.stdout, self.style).execute_factory(
            factory, count, options, execution_context, self.profiler
        )

        return result

    def _handle_factory_error(
        self, factory: type[F], error: Exception, options: SeedingOptions
    ) -> None:
        """Handle errors during factory processing"""
        error_msg = f"[ERROR] Failed processing {factory.__name__}: {error}"
        self.stdout.write(self.style.ERROR(error_msg))

        if options.debug:
            self.stdout.write(traceback.format_exc())

        self.total_errors += 1

    def _parse_model_counts(
        self, model_counts_str: str | None
    ) -> dict[str, int]:
        """Parse model-specific counts from string"""
        if not model_counts_str:
            return {}

        model_counts = {}

        for pair in model_counts_str.split(","):
            try:
                model_name, count = pair.split("=")
                model_counts[model_name.strip()] = int(count.strip())
            except ValueError:
                self.stdout.write(
                    self.style.ERROR(f"Invalid model count format: {pair}")
                )

        return model_counts

    def _generate_final_report(self, options: SeedingOptions) -> None:
        """Generate final execution report"""
        session_duration = time.time() - self.session_start_time

        self.stdout.write(
            self.style.SUCCESS("\n[SUCCESS] Seeding completed successfully!")
        )
        self.stdout.write("=" * 50)

        self.stdout.write("[*] Session Statistics:")
        self.stdout.write(f"  • Duration: {session_duration:.2f}s")
        self.stdout.write(f"  • Total Records Created: {self.total_created}")
        self.stdout.write(f"  • Total Errors: {self.total_errors}")
        self.stdout.write(
            f"  • Success Rate: {self._calculate_success_rate():.1f}%"
        )
        self.stdout.write(
            f"  • Average Rate: {self.total_created / session_duration:.1f} records/second"
        )

        if self.factory_results:
            self.stdout.write("\n[*] Factory Results:")
            for factory_name, result in self.factory_results.items():
                self.stdout.write(
                    f"  • {factory_name:<30}: {result.created:>4}/{result.requested:<4} "
                    f"{result.model_name} ({result.success_rate:.1f}%)"
                )

                if result.errors and options.debug:
                    for error in result.errors[:3]:
                        self.stdout.write(f"    [ERROR] {error}")
                    if len(result.errors) > 3:
                        self.stdout.write(
                            f"    ... and {len(result.errors) - 3} more errors"
                        )

        if options.performance_report and hasattr(self.profiler, "metrics"):
            self.stdout.write("\n[*] Performance Report:")
            self.stdout.write(self.profiler.generate_report())

    def _calculate_success_rate(self) -> float:
        """Calculate overall success rate"""
        total_attempted = self.total_created + self.total_errors
        return (
            (self.total_created / total_attempted * 100)
            if total_attempted > 0
            else 0
        )

    def _handle_fatal_error(self, error: Exception) -> None:
        """Handle fatal errors"""
        self.stdout.write(
            self.style.ERROR(
                f"\n[FATAL ERROR] Fatal error during seeding: {error}"
            )
        )

        logger.error(
            "Fatal seeding error",
            # The exception is passed in, so name it rather than relying
            # on sys.exc_info(): this helper is called from the handler,
            # but nothing in its signature says it has to be.
            exc_info=error,
            extra={
                "session_duration": time.time() - self.session_start_time
                if self.session_start_time
                else 0,
                "total_created": self.total_created,
                "total_errors": self.total_errors,
            },
        )
