"""``migration_preflight`` and the classifier behind it.

Most cases replay the real migration graph with no database: a deploy is
"everything applied except these migrations and their dependents", the
applied state is what the serving release's models look like, and the
pending plan is classified on top of it. That covers the incident this
exists for — v3.77.0's ``RenameField`` of the shared SEO columns, which
500'd the previous release for the length of the rollout — and the
correct two-step precedent (``page_config`` 0025/0026).

Synthetic migrations cover the shapes the history does not: a contract
``RunSQL`` with and without ``contract_of``, NOT NULL columns with and
without ``db_default``, ``accepted_downtime``, router scoping. Constraints
have their own module (``test_migration_preflight_constraints``).

The command itself runs against the test database twice: fully
migrated (safe), and with ``blog`` rolled back one migration inside the
``TestCase`` transaction (blocked), which also pins the private
``MigrationExecutor._create_project_state`` the command relies on.
"""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ProjectState
from django.test import TestCase
from django_tenants.utils import get_public_schema_name

from core.management.commands.migration_preflight import (
    recorded_plan,
    unfinished,
)
from tests.utils.migration_plans import (
    classify_deploy,
    deploy,
    migration_of,
    reasons_of,
    serving_now,
)


@pytest.fixture(scope="module")
def serving_at_blog_0034():
    return deploy(("blog", "0035_seo_translated_fields"))


class TestTheV3770Incident:
    def test_the_shared_seo_rename_is_blocked(self, serving_at_blog_0034):
        findings = classify_deploy(*serving_at_blog_0034)
        reasons = reasons_of(findings, ("blog", "0035_seo_translated_fields"))

        for column in ("seo_title", "seo_description", "seo_keywords"):
            assert (
                f"removes column blog_blogpost.{column}, which the serving "
                "release still reads"
            ) in reasons

    def test_translated_columns_without_db_default_are_blocked(
        self, serving_at_blog_0034
    ):
        findings = classify_deploy(*serving_at_blog_0034)
        reasons = reasons_of(findings, ("blog", "0035_seo_translated_fields"))

        assert (
            "adds NOT NULL column blog_blogpost_translation.seo_title "
            "without db_default; the serving release's INSERTs do not "
            "name it"
        ) in reasons

    def test_dropping_columns_created_in_the_same_deploy_is_safe(
        self, serving_at_blog_0034
    ):
        findings = classify_deploy(*serving_at_blog_0034)

        assert (
            reasons_of(findings, ("blog", "0037_remove_shared_seo_fields"))
            == []
        )

    def test_the_history_table_drop_is_blocked(self):
        findings = classify_deploy(
            *deploy(("product", "0044_seo_translated_fields"))
        )
        reasons = reasons_of(
            findings, ("product", "0046_remove_shared_seo_fields")
        )

        assert (
            "removes column product_historicalproduct.seo_title, which the "
            "serving release still reads"
        ) in reasons


class TestTheTwoStepPrecedent:
    def test_nullable_then_state_only_removal_is_safe(self):
        findings = classify_deploy(
            *deploy(("page_config", "0025_navigation_drop_json_from_state"))
        )

        assert (
            reasons_of(
                findings,
                ("page_config", "0025_navigation_drop_json_from_state"),
            )
            == []
        )


DROP = migrations.RunSQL(
    "ALTER TABLE page_config_navigationmenu DROP COLUMN IF EXISTS items",
    reverse_sql=migrations.RunSQL.noop,
)
EXPAND = ("page_config", "0025_navigation_drop_json_from_state")


class TestContractMigrations:
    def _serving_after_expand(self):
        state, applied, _plan = deploy(
            ("page_config", "0026_navigation_drop_json_columns")
        )
        return state, applied

    def test_a_contract_after_its_expand_was_deployed_is_safe(self):
        state, applied = self._serving_after_expand()
        contract = migration_of(
            "page_config", "0999_drop", [DROP], contract_of=[EXPAND]
        )

        assert classify_deploy(state, applied, [contract]) == []

    def test_a_contract_in_the_same_deploy_as_its_expand_is_blocked(self):
        state, applied, plan = deploy(EXPAND)
        contract = migration_of(
            "page_config", "0999_drop", [DROP], contract_of=[EXPAND]
        )

        reasons = reasons_of(
            classify_deploy(state, applied, [*plan, contract]),
            ("page_config", "0999_drop"),
        )

        assert reasons == [
            (
                "contract_of page_config.0025_navigation_drop_json_from_state "
                "is pending in this same deploy; deploy the release that "
                "contains it first"
            )
        ]

    def test_destructive_sql_without_contract_of_is_blocked(self):
        state, applied = self._serving_after_expand()

        findings = classify_deploy(
            state, applied, [migration_of("page_config", "0999_drop", [DROP])]
        )

        assert [f.reason for f in findings] == [
            (
                "RunSQL drops, renames or sets NOT NULL; declare contract_of "
                "naming the migration that took the columns out of state"
            )
        ]

    def test_an_unknown_contract_target_is_blocked(self):
        state, applied = self._serving_after_expand()
        contract = migration_of(
            "page_config",
            "0999_drop",
            [DROP],
            contract_of=[("page_config", "0998_missing")],
        )

        assert [
            f.reason for f in classify_deploy(state, applied, [contract])
        ] == [
            (
                "contract_of page_config.0998_missing is not an applied "
                "migration of this schema"
            )
        ]

    @pytest.mark.parametrize(
        ("sql", "key"),
        [
            (
                "ALTER TABLE country_country DROP COLUMN alpha_3",
                "column country_country.alpha_3",
            ),
            (
                (
                    'ALTER TABLE IF EXISTS ONLY "country_country" ALTER '
                    'phone_code DROP NOT NULL, DROP IF EXISTS "alpha_3"'
                ),
                "column country_country.alpha_3",
            ),
            (
                (
                    "UPDATE country_country SET alpha_3 = ''; alter table "
                    "public.country_country rename alpha_3 to iso3"
                ),
                "column country_country.alpha_3",
            ),
            (
                "ALTER TABLE public . country_country DROP COLUMN alpha_3",
                "column country_country.alpha_3",
            ),
            (
                (
                    "ALTER TABLE country_country -- the old code\n"
                    "DROP COLUMN /* obsolete */ alpha_3"
                ),
                "column country_country.alpha_3",
            ),
            (
                "ALTER TABLE country_country RENAME TO nation",
                "table country_country",
            ),
            (
                "DROP TABLE IF EXISTS gone_already, country_country CASCADE",
                "table country_country",
            ),
        ],
    )
    def test_sql_removing_what_the_serving_state_holds_is_blocked(
        self, sql, key
    ):
        # A declared ``contract_of`` is not enough: the migration it names
        # must have taken the column out of the state.
        state, applied = serving_now()
        contract = migration_of(
            "country",
            "0999_drop",
            [migrations.RunSQL(sql)],
            contract_of=[("country", "0015_image_flag_servable")],
        )

        assert [
            f.reason for f in classify_deploy(state, applied, [contract])
        ] == [f"removes {key}, which the serving release still reads"]

    def test_dropping_the_rates_country_after_the_expand_is_blocked(self):
        # The case this exists for: ``0025`` kept ``country`` in the state,
        # so a contract of it would have dropped a column in use.
        state, applied, _plan = deploy(
            ("shipping", "0026_shipping_rate_zone_rerun")
        )
        contract = migration_of(
            "shipping",
            "0999_drop",
            [
                migrations.RunSQL(
                    "ALTER TABLE shipping_shippingrate DROP COLUMN country_id"
                )
            ],
            contract_of=[("shipping", "0025_shipping_rate_zone_required")],
        )

        assert [
            f.reason for f in classify_deploy(state, applied, [contract])
        ] == [
            (
                "removes column shipping_shippingrate.country_id, which the "
                "serving release still reads"
            )
        ]

    def test_every_contract_in_the_history_is_safe_after_its_expand(self):
        # The control: real contracts, each on the state just before it.
        loader = MigrationLoader(None, ignore_no_migrations=True)
        contracts = [
            key
            for key, migration in loader.graph.nodes.items()
            if getattr(migration, "contract_of", ())
        ]
        assert contracts

        for key in contracts:
            state, applied, plan = deploy(key)
            migration = next(m for m in plan if (m.app_label, m.name) == key)
            assert (
                reasons_of(classify_deploy(state, applied, [migration]), key)
                == []
            )

    def test_a_fresh_schema_runs_the_contract(self):
        contract = migration_of(
            "page_config", "0999_drop", [DROP], contract_of=[EXPAND]
        )

        assert classify_deploy(ProjectState(), frozenset(), [contract]) == []

    @pytest.mark.parametrize(
        "sql",
        [
            "CREATE INDEX foo ON page_config_navigationmenu (slot)",
            "ALTER TABLE page_config_navigationmenu ALTER slot DROP DEFAULT",
            "ALTER TABLE page_config_navigationmenu DROP CONSTRAINT foo",
            "ALTER TABLE page_config_navigationmenu RENAME CONSTRAINT a TO b",
            "ALTER TABLE page_config_navigationmenu ADD COLUMN n int DEFAULT 0",
            (
                "ALTER TABLE page_config_navigationmenu ALTER note SET "
                "DEFAULT 'it''s a DROP COLUMN slot' /* DROP COLUMN slot */"
            ),
        ],
    )
    def test_sql_that_removes_nothing_needs_no_declaration(self, sql):
        state, applied = self._serving_after_expand()
        migration = migration_of(
            "page_config", "0999_sql", [migrations.RunSQL(sql)]
        )

        assert classify_deploy(state, applied, [migration]) == []


def _add(field: models.Field):
    return migration_of(
        "country",
        "0999_add",
        [migrations.AddField("country", "postal_code_note", field)],
    )


class TestAddingAndTighteningColumns:
    def test_not_null_with_db_default_is_safe(self):
        # The shape of country/0011_country_postal_code_format.
        field = models.CharField(max_length=50, default="", db_default="")

        assert classify_deploy(*serving_now(), [_add(field)]) == []

    def test_nullable_is_safe(self):
        field = models.CharField(max_length=50, null=True)

        assert classify_deploy(*serving_now(), [_add(field)]) == []

    def test_not_null_with_only_a_python_default_is_blocked(self):
        field = models.CharField(max_length=50, default="")

        assert [
            f.reason for f in classify_deploy(*serving_now(), [_add(field)])
        ] == [
            (
                "adds NOT NULL column country_country.postal_code_note "
                "without db_default; the serving release's INSERTs do not "
                "name it"
            )
        ]

    def test_a_not_null_column_on_a_new_table_is_safe(self):
        created = migration_of(
            "country",
            "0999_create",
            [
                migrations.CreateModel(
                    "Brand",
                    [
                        ("id", models.BigAutoField(primary_key=True)),
                        ("name", models.CharField(max_length=10)),
                    ],
                ),
                migrations.AddField(
                    "brand", "code", models.CharField(max_length=10)
                ),
            ],
        )

        assert classify_deploy(*serving_now(), [created]) == []

    def test_making_a_nullable_column_not_null_is_blocked(self):
        state, applied = serving_now()
        # The serving release already has the column, nullable.
        migrations.AddField(
            "country",
            "postal_code_note",
            models.CharField(max_length=50, null=True),
        ).state_forwards("country", state)
        tighten = migration_of(
            "country",
            "0999_tighten",
            [
                migrations.AlterField(
                    "country",
                    "postal_code_note",
                    models.CharField(max_length=50, default=""),
                )
            ],
        )

        findings = classify_deploy(state, applied, [tighten])

        assert [f.reason for f in findings] == [
            (
                "makes column country_country.postal_code_note NOT NULL "
                "without db_default; the serving release may still write NULL"
            )
        ]


class TestRenamesAndDeletes:
    def test_a_state_only_rename_that_keeps_the_column_is_safe(self):
        rename = migration_of(
            "country",
            "0999_rename",
            [
                migrations.SeparateDatabaseAndState(
                    state_operations=[
                        migrations.RenameField("country", "alpha_3", "iso3"),
                    ],
                    database_operations=[],
                )
            ],
        )

        assert classify_deploy(*serving_now(), [rename]) == []

    def test_a_real_rename_is_blocked(self):
        findings = classify_deploy(
            *serving_now(),
            [
                migration_of(
                    "country",
                    "0999_rename",
                    [migrations.RenameField("country", "alpha_3", "iso3")],
                )
            ],
        )

        assert [f.reason for f in findings] == [
            (
                "removes column country_country.alpha_3, which the serving "
                "release still reads"
            )
        ]

    def test_a_dropped_table_is_reported_once_not_per_column(self):
        findings = classify_deploy(
            *serving_now(),
            [
                migration_of(
                    "page_config",
                    "0999_delete",
                    [migrations.DeleteModel("LegalDocumentVersion")],
                )
            ],
        )

        assert [f.reason for f in findings] == [
            (
                "removes table page_config_legaldocumentversion, which the "
                "serving "
                "release still reads"
            )
        ]

    def test_accepted_downtime_reports_without_blocking(self):
        findings = classify_deploy(
            *serving_now(),
            [
                migration_of(
                    "country",
                    "0999_rename",
                    [migrations.RenameField("country", "alpha_3", "iso3")],
                    accepted_downtime="maintenance window 2026-10-01",
                )
            ],
        )

        assert len(findings) == 1
        assert not findings[0].blocking
        assert findings[0].accepted_downtime == "maintenance window 2026-10-01"

    def test_an_app_the_router_keeps_out_of_the_schema_is_ignored(self):
        findings = classify_deploy(
            *serving_now(),
            [
                migration_of(
                    "country",
                    "0999_rename",
                    [migrations.RenameField("country", "alpha_3", "iso3")],
                )
            ],
            allow=lambda app_label, **hints: app_label != "country",
        )

        assert findings == []


def test_a_fresh_schema_passes_the_whole_history():
    loader = MigrationLoader(None, ignore_no_migrations=True)
    graph = loader.graph
    order: list[tuple[str, str]] = []
    for leaf in graph.leaf_nodes():
        for key in graph.forwards_plan(leaf):
            if key not in order:
                order.append(key)

    findings = classify_deploy(
        ProjectState(real_apps=loader.unmigrated_apps),
        frozenset(),
        [graph.nodes[key] for key in order],
    )

    assert findings == []


NOTIFICATION_SERVES = (
    "notification",
    "0020_remove_german_translations_after_rollout",
)
NOTIFICATION_COLUMN = ("notification", "0021_dispatch_key_pushed_at")
NOTIFICATION_UNIQUE = ("notification", "0022_notification_dispatch_key_unique")


def _preflight() -> str:
    out = StringIO()
    call_command("migration_preflight", stdout=out, stderr=StringIO())
    return out.getvalue()


class TestCommand(TestCase):
    def test_a_fully_migrated_database_is_safe(self):
        out = StringIO()

        call_command("migration_preflight", stdout=out)

        assert "public: 0 pending" in out.getvalue()
        assert "migration preflight: safe" in out.getvalue()

    def test_the_serving_state_is_the_one_migrate_starts_from(self):
        executor = MigrationExecutor(connection)

        state = executor._create_project_state(with_applied_migrations=True)

        assert isinstance(state, ProjectState)
        assert ("blog", "blogpost") in state.models

    def test_a_pending_destructive_migration_is_refused(self):
        # Transactional DDL: the TestCase rollback re-applies nothing and
        # leaves the worker's database at the latest migration.
        MigrationExecutor(connection).migrate(
            [("blog", "0036_copy_seo_into_translations")]
        )
        err = StringIO()

        with pytest.raises(CommandError, match="would break the release"):
            call_command("migration_preflight", stdout=StringIO(), stderr=err)

        assert "BLOCK blog.0037_remove_shared_seo_fields" in err.getvalue()
        assert "removes column blog_blogpost.shared_seo_title" in err.getvalue()

    def test_a_retry_after_a_partial_apply_is_judged_from_the_serving_release(
        self,
    ):
        # The serving release is at 0020; the deploy adds a column (0021)
        # and builds a unique constraint on it in a migration of its own
        # (0022), the repository's own shape. The first attempt passes,
        # commits 0021, and 0022 times out on its lock.
        MigrationExecutor(connection).migrate([NOTIFICATION_SERVES])
        assert "public: 2 pending\n" in _preflight()
        MigrationExecutor(connection).migrate([NOTIFICATION_COLUMN])

        out = _preflight()

        assert (
            "public: 2 pending, 1 applied by an attempt that did not finish\n"
        ) in out
        assert out.endswith("migration preflight: safe\n")
        assert recorded_plan(get_public_schema_name()) == frozenset(
            {NOTIFICATION_COLUMN, NOTIFICATION_UNIQUE}
        )

    def test_without_a_record_the_applied_migrations_are_the_serving_release(
        self,
    ):
        # Nothing says a deploy is unfinished, so 0021 is the serving
        # release's: its column is one the old code writes.
        MigrationExecutor(connection).migrate([NOTIFICATION_COLUMN])
        err = StringIO()

        with pytest.raises(CommandError, match="would break the release"):
            call_command("migration_preflight", stdout=StringIO(), stderr=err)

        assert (
            "BLOCK notification.0022_notification_dispatch_key_unique"
        ) in err.getvalue()
        assert recorded_plan(get_public_schema_name()) == frozenset()

    def test_a_retry_still_refuses_an_unsafe_pending_migration(self):
        MigrationExecutor(connection).migrate([NOTIFICATION_SERVES])
        _preflight()
        MigrationExecutor(connection).migrate([NOTIFICATION_COLUMN])
        MigrationExecutor(connection).migrate(
            [("blog", "0036_copy_seo_into_translations")]
        )
        err = StringIO()

        with pytest.raises(CommandError, match="would break the release"):
            call_command("migration_preflight", stdout=StringIO(), stderr=err)

        blocked = [
            line for line in err.getvalue().splitlines() if line[:6] == "BLOCK "
        ]
        assert blocked == [
            "BLOCK blog.0037_remove_shared_seo_fields: Remove field "
            f"shared_seo_{field} from blogpost"
            for field in ("description", "keywords", "title")
        ]
        # A refusal writes nothing: the record is still the first attempt's.
        assert recorded_plan(get_public_schema_name()) == frozenset(
            {NOTIFICATION_COLUMN, NOTIFICATION_UNIQUE}
        )


class TestUnfinishedDeploy:
    APPLIED = frozenset({("a", "0001"), ("a", "0002")})

    def test_no_record_leaves_nothing_out(self):
        assert unfinished({"public": self.APPLIED}, {}) == {}

    def test_a_finished_deploy_leaves_nothing_out(self):
        assert (
            unfinished(
                {"public": self.APPLIED, "store": self.APPLIED},
                {"public": frozenset({("a", "0002")}), "store": frozenset()},
            )
            == {}
        )

    def test_a_schema_that_finished_waits_for_the_others(self):
        # migrate_schemas ran public, then stopped in the store: no pod of
        # the new release serves either schema yet.
        planned = frozenset({("a", "0002")})

        assert unfinished(
            {"public": self.APPLIED, "store": frozenset({("a", "0001")})},
            {"public": planned, "store": planned},
        ) == {"public": planned, "store": planned}
