"""Prepare a release before its pods roll, in one Django process.

The Argo CD PreSync hook of grooveshop-infrastructure prepares a release
once per deploy, on the new image, while the release before still serves.
This is the one command its job runs (``core.management.release_steps``).
``after_release`` is its other half, once the release serves.
"""

from __future__ import annotations

from core.management.release_steps import ReleaseStepsCommand, Step


class Command(ReleaseStepsCommand):
    help = (
        "Run every step that prepares a release before its pods roll: "
        "migration preflight, migrations, settings check, static files, "
        "search settings, recommendation slots, record of offers, serving "
        "marker."
    )
    label = "prepare"
    stopped = "The deploy stops."
    steps = (
        Step("migration_preflight", "deploy safety"),
        Step("migrate_schemas", "tenant-aware"),
        Step("check_store_settings", "stored settings pass their validators"),
        Step("collectstatic", "static files", {"interactive": False}),
        Step(
            "meilisearch_apply_settings",
            "index settings",
            {"all_tenants": True},
            gate=False,
            advice=(
                "Index settings are DRIFTED for the stores named above, and "
                "search will misbehave (sort and filter queries can fail) until "
                "they are applied: once Meilisearch is reachable, run "
                "manage.py meilisearch_apply_settings --all-tenants"
            ),
        ),
        Step(
            "backfill_recommendation_slots",
            "missing recommendation slots",
            gate=False,
            advice="Run manage.py backfill_recommendation_slots again",
        ),
        Step(
            "backfill_offered_prices",
            "offers from before their record",
            {"all_tenants": True},
        ),
        Step(
            "mark_migrations_may_serve", "this release may serve from here on"
        ),
    )
