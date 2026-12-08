"""Run one factory for ``seed_all``: in batches, validating translations,
retrying the errors a retry can fix and recording the rest in the result."""

import logging
import time
from typing import Any

from django.core.exceptions import ValidationError
from django.db import (
    IntegrityError,
    transaction,
)
from django.db.models import Model

from devtools.factories import (
    CustomDjangoModelFactory,
    TranslationUtilities,
)
from devtools.utils.dependencies import F
from devtools.utils.profiler import FactoryProfiler
from devtools.utils.seed_options import FactoryResult, SeedingOptions

logger = logging.getLogger(__name__)


class FactoryExecutor:
    """Handles factory execution with error handling and retries"""

    def __init__(self, stdout, style):
        self.stdout = stdout
        self.style = style

    def execute_factory(
        self,
        factory: type[F],
        count: int,
        options: SeedingOptions,
        execution_context: dict[str, Any],
        profiler: FactoryProfiler | None = None,
    ) -> FactoryResult:
        """Execute a factory and return results"""
        model_name = factory._meta.model.__name__
        result = FactoryResult(
            factory_name=factory.__name__,
            model_name=model_name,
            created=0,
            requested=count,
        )

        if profiler and options.performance_report:
            with profiler.profile_factory(factory, count) as metrics:
                result.created = self._create_records(
                    factory, count, options, execution_context, result, metrics
                )
        else:
            result.created = self._create_records(
                factory, count, options, execution_context, result
            )

        return result

    def _create_records(
        self,
        factory: type[F],
        count: int,
        options: SeedingOptions,
        execution_context: dict[str, Any],
        result: FactoryResult,
        metrics=None,
    ) -> int:
        """Create records in batches"""
        created_count = 0

        for batch_start in range(0, count, options.batch_size):
            batch_end = min(batch_start + options.batch_size, count)
            batch_count = batch_end - batch_start

            batch_created = self._create_batch(
                factory,
                batch_count,
                options,
                execution_context,
                result,
                metrics,
            )
            created_count += batch_created

            if count > 50:
                progress = (batch_end / count) * 100
                self.stdout.write(f"    Progress: {progress:.1f}%", ending="\r")

        return created_count

    @transaction.atomic
    def _create_batch(
        self,
        factory: type[F],
        batch_count: int,
        options: SeedingOptions,
        execution_context: dict[str, Any],
        result: FactoryResult,
        metrics=None,
    ) -> int:
        """Create a batch of records"""
        created_count = 0

        for _ in range(batch_count):
            try:
                instance = self._create_instance(factory, execution_context)

                if not options.skip_translation_validation:
                    self._validate_instance_translations(instance, factory)

                created_count += 1

                if metrics:
                    metrics.success_count += 1

            except Exception as e:
                self._handle_creation_error(e, factory, result, metrics)

                if self._should_retry(e, options):
                    retry_result = self._retry_creation(
                        factory, execution_context, options
                    )
                    if retry_result:
                        created_count += 1

        return created_count

    def _create_instance(
        self, factory: type[F], context: dict[str, Any]
    ) -> Model:
        """Create a single instance with context"""
        if (
            isinstance(factory, type)
            and issubclass(factory, CustomDjangoModelFactory)
            and hasattr(factory, "locale_aware")
            and factory.locale_aware
        ):
            self._apply_locale_context(factory, context)

        return factory.create()

    def _apply_locale_context(
        self, factory: type[F], context: dict[str, Any]
    ) -> None:
        """Apply locale-specific context to factory"""
        market = context.get("market", "global")

        # This could be enhanced to actually configure the factory
        # based on market/locale settings
        logger.debug(
            f"Applying locale context for market {market} to {factory.__name__}"
        )

    def _validate_instance_translations(
        self, instance: Model, factory: type[F]
    ) -> None:
        """Validate translation completeness"""
        if TranslationUtilities.validate_translation_completeness(
            instance, factory._meta.model
        ):
            logger.debug(f"Translations validated for {instance}")
        else:
            logger.warning(f"Incomplete translations for {instance}")

    def _handle_creation_error(
        self,
        error: Exception,
        factory: type[F],
        result: FactoryResult,
        metrics=None,
    ) -> None:
        """Handle errors during instance creation"""
        error_msg = f"Failed to create {factory._meta.model.__name__}: {error}"
        logger.error(error_msg)
        result.errors.append(str(error))

        if metrics:
            metrics.error_count += 1
            metrics.errors.append(str(error))

    def _should_retry(self, error: Exception, options: SeedingOptions) -> bool:
        """Determine if creation should be retried"""
        retry_errors = (IntegrityError, ValidationError)
        return isinstance(error, retry_errors) and options.max_retries > 0

    def _retry_creation(
        self, factory: type[F], context: dict[str, Any], options: SeedingOptions
    ) -> bool:
        """Retry instance creation with exponential backoff"""
        for attempt in range(options.max_retries):
            try:
                time.sleep(0.1 * (2**attempt))
                self._create_instance(factory, context)
                logger.info(
                    f"Retry successful for {factory.__name__} on attempt {attempt + 1}"
                )
                return True

            except Exception as e:
                logger.warning(
                    f"Retry {attempt + 1} failed for {factory.__name__}: {e}"
                )

        logger.error(f"All retries failed for {factory.__name__}")
        return False
