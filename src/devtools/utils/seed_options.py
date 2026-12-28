"""What ``seed_all`` is asked to do (``SeedingOptions``) and what a factory
returned (``FactoryResult``), with the defaults read from settings."""

from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

from django.conf import settings

from devtools.utils.seed_reset import parse_app_names

DEFAULT_COUNT = getattr(settings, "SEED_DEFAULT_COUNT", 10)


BATCH_SIZE = getattr(settings, "SEED_BATCH_SIZE", 10)


MAX_RETRY_ATTEMPTS = getattr(settings, "SEED_MAX_RETRY_ATTEMPTS", 3)


@dataclass
class SeedingOptions:
    """Encapsulates all seeding options for better type safety"""

    count: int = DEFAULT_COUNT
    model_counts: str | None = None
    locales: str | None = None
    market: str = "global"
    batch_size: int = BATCH_SIZE
    max_retries: int = MAX_RETRY_ATTEMPTS
    dry_run: bool = False
    apps: str | None = None
    exclude_apps: str | None = None
    models: str | None = None
    exclude_models: str | None = None
    show_dependencies: bool = False
    performance_report: bool = False
    skip_translation_validation: bool = False
    reset: bool = False
    reset_apps: list[str] | None = None
    continue_on_error: bool = True
    debug: bool = False

    @classmethod
    def from_dict(cls, options: dict[str, Any]) -> SeedingOptions:
        """Create SeedingOptions from command options dict"""
        known = {k: v for k, v in options.items() if hasattr(cls, k)}
        if known.get("reset_apps") is not None:
            known["reset_apps"] = parse_app_names(known["reset_apps"])
        return cls(**known)


@dataclass
class FactoryResult:
    """Result of factory execution"""

    factory_name: str
    model_name: str
    created: int
    requested: int
    errors: list[str] = dataclass_field(default_factory=list)

    @property
    def success_rate(self) -> float:
        return (
            (self.created / self.requested * 100) if self.requested > 0 else 0.0
        )
