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
without ``db_default``, constraints on tables in use,
``accepted_downtime``, router scoping.

The command itself runs against the test database twice: fully
migrated (safe), and with ``blog`` rolled back one migration inside the
``TestCase`` transaction (blocked), which also pins the private
``MigrationExecutor._create_project_state`` the command relies on.
"""

from __future__ import annotations

from io import StringIO

import pytest
from django.contrib.postgres.operations import AddConstraintNotValid
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ProjectState
from django.test import TestCase

from core.db.migration_operations import AddUniqueConstraintAdaptively
from core.db.migration_safety import Finding, classify

MAX_LENGTH = 63


def _allow_everything(app_label, **hints):
    return True


def _deploy(*first_pending: tuple[str, str]):
    """(applied state, applied keys, pending migrations) for a deploy that
    applies ``first_pending`` and everything depending on them."""
    loader = MigrationLoader(None, ignore_no_migrations=True)
    graph = loader.graph
    pending: set[tuple[str, str]] = set()
    for key in first_pending:
        pending.update(graph.backwards_plan(key))
    order: list[tuple[str, str]] = []
    for leaf in graph.leaf_nodes():
        for key in graph.forwards_plan(leaf):
            if key not in order:
                order.append(key)
    applied = [key for key in order if key not in pending]
    state = graph.make_state(
        nodes=applied, at_end=True, real_apps=loader.unmigrated_apps
    )
    plan = [graph.nodes[key] for key in order if key in pending]
    return state, frozenset(applied), plan


def _classify(
    state, applied, plan, *, allow=_allow_everything
) -> list[Finding]:
    return classify(
        plan, state, allow=allow, applied=applied, max_length=MAX_LENGTH
    )


def _reasons(findings: list[Finding], migration: tuple[str, str]) -> list[str]:
    return [f.reason for f in findings if f.migration == migration]


def _migration(app_label: str, name: str, operations, **attributes):
    """A migration as a file declares it: attributes on the class."""
    cls = type(
        "Migration",
        (migrations.Migration,),
        {"operations": operations, **attributes},
    )
    return cls(name, app_label)


@pytest.fixture(scope="module")
def serving_at_blog_0034():
    return _deploy(("blog", "0035_seo_translated_fields"))


class TestTheV3770Incident:
    def test_the_shared_seo_rename_is_blocked(self, serving_at_blog_0034):
        findings = _classify(*serving_at_blog_0034)
        reasons = _reasons(findings, ("blog", "0035_seo_translated_fields"))

        for column in ("seo_title", "seo_description", "seo_keywords"):
            assert (
                f"removes column blog_blogpost.{column}, which the serving "
                "release still reads"
            ) in reasons

    def test_translated_columns_without_db_default_are_blocked(
        self, serving_at_blog_0034
    ):
        findings = _classify(*serving_at_blog_0034)
        reasons = _reasons(findings, ("blog", "0035_seo_translated_fields"))

        assert (
            "adds NOT NULL column blog_blogpost_translation.seo_title "
            "without db_default; the serving release's INSERTs do not "
            "name it"
        ) in reasons

    def test_dropping_columns_created_in_the_same_deploy_is_safe(
        self, serving_at_blog_0034
    ):
        findings = _classify(*serving_at_blog_0034)

        assert (
            _reasons(findings, ("blog", "0037_remove_shared_seo_fields")) == []
        )

    def test_the_history_table_drop_is_blocked(self):
        findings = _classify(
            *_deploy(("product", "0044_seo_translated_fields"))
        )
        reasons = _reasons(
            findings, ("product", "0046_remove_shared_seo_fields")
        )

        assert (
            "removes column product_historicalproduct.seo_title, which the "
            "serving release still reads"
        ) in reasons


class TestTheTwoStepPrecedent:
    def test_nullable_then_state_only_removal_is_safe(self):
        findings = _classify(
            *_deploy(("page_config", "0025_navigation_drop_json_from_state"))
        )

        assert (
            _reasons(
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
        state, applied, _plan = _deploy(
            ("page_config", "0026_navigation_drop_json_columns")
        )
        return state, applied

    def test_a_contract_after_its_expand_was_deployed_is_safe(self):
        state, applied = self._serving_after_expand()
        contract = _migration(
            "page_config", "0999_drop", [DROP], contract_of=[EXPAND]
        )

        assert _classify(state, applied, [contract]) == []

    def test_a_contract_in_the_same_deploy_as_its_expand_is_blocked(self):
        state, applied, plan = _deploy(EXPAND)
        contract = _migration(
            "page_config", "0999_drop", [DROP], contract_of=[EXPAND]
        )

        reasons = _reasons(
            _classify(state, applied, [*plan, contract]),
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

        findings = _classify(
            state, applied, [_migration("page_config", "0999_drop", [DROP])]
        )

        assert [f.reason for f in findings] == [
            (
                "RunSQL drops, renames or sets NOT NULL; declare contract_of "
                "naming the migration that took the columns out of state"
            )
        ]

    def test_an_unknown_contract_target_is_blocked(self):
        state, applied = self._serving_after_expand()
        contract = _migration(
            "page_config",
            "0999_drop",
            [DROP],
            contract_of=[("page_config", "0998_missing")],
        )

        assert [f.reason for f in _classify(state, applied, [contract])] == [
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
        state, applied = _serving_now()
        contract = _migration(
            "country",
            "0999_drop",
            [migrations.RunSQL(sql)],
            contract_of=[("country", "0015_image_flag_servable")],
        )

        assert [f.reason for f in _classify(state, applied, [contract])] == [
            f"removes {key}, which the serving release still reads"
        ]

    def test_dropping_the_rates_country_after_the_expand_is_blocked(self):
        # The case this exists for: ``0025`` kept ``country`` in the state,
        # so a contract of it would have dropped a column in use.
        state, applied, _plan = _deploy(
            ("shipping", "0026_shipping_rate_zone_rerun")
        )
        contract = _migration(
            "shipping",
            "0999_drop",
            [
                migrations.RunSQL(
                    "ALTER TABLE shipping_shippingrate DROP COLUMN country_id"
                )
            ],
            contract_of=[("shipping", "0025_shipping_rate_zone_required")],
        )

        assert [f.reason for f in _classify(state, applied, [contract])] == [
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
            state, applied, plan = _deploy(key)
            migration = next(m for m in plan if (m.app_label, m.name) == key)
            assert _reasons(_classify(state, applied, [migration]), key) == []

    def test_a_fresh_schema_runs_the_contract(self):
        contract = _migration(
            "page_config", "0999_drop", [DROP], contract_of=[EXPAND]
        )

        assert _classify(ProjectState(), frozenset(), [contract]) == []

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
        migration = _migration(
            "page_config", "0999_sql", [migrations.RunSQL(sql)]
        )

        assert _classify(state, applied, [migration]) == []


def _serving_now():
    loader = MigrationLoader(None, ignore_no_migrations=True)
    nodes = loader.graph.leaf_nodes()
    return (
        loader.graph.make_state(
            nodes=nodes, at_end=True, real_apps=loader.unmigrated_apps
        ),
        frozenset(loader.graph.nodes),
    )


def _add(field: models.Field):
    return _migration(
        "country",
        "0999_add",
        [migrations.AddField("country", "postal_code_note", field)],
    )


class TestAddingAndTighteningColumns:
    def test_not_null_with_db_default_is_safe(self):
        # The shape of country/0011_country_postal_code_format.
        field = models.CharField(max_length=50, default="", db_default="")

        assert _classify(*_serving_now(), [_add(field)]) == []

    def test_nullable_is_safe(self):
        field = models.CharField(max_length=50, null=True)

        assert _classify(*_serving_now(), [_add(field)]) == []

    def test_not_null_with_only_a_python_default_is_blocked(self):
        field = models.CharField(max_length=50, default="")

        assert [
            f.reason for f in _classify(*_serving_now(), [_add(field)])
        ] == [
            (
                "adds NOT NULL column country_country.postal_code_note "
                "without db_default; the serving release's INSERTs do not "
                "name it"
            )
        ]

    def test_a_not_null_column_on_a_new_table_is_safe(self):
        created = _migration(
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

        assert _classify(*_serving_now(), [created]) == []

    def test_making_a_nullable_column_not_null_is_blocked(self):
        state, applied = _serving_now()
        # The serving release already has the column, nullable.
        migrations.AddField(
            "country",
            "postal_code_note",
            models.CharField(max_length=50, null=True),
        ).state_forwards("country", state)
        tighten = _migration(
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

        findings = _classify(state, applied, [tighten])

        assert [f.reason for f in findings] == [
            (
                "makes column country_country.postal_code_note NOT NULL "
                "without db_default; the serving release may still write NULL"
            )
        ]


CHECK = models.CheckConstraint(
    condition=models.Q(phone_code__gte=1), name="country_phone_code_gte_1"
)
UNIQUE = models.UniqueConstraint(
    fields=["phone_code"],
    condition=models.Q(phone_code__gte=1),
    name="country_phone_code_once",
)
SERVED = ("country", "0015_image_flag_servable")


def _undeclared(constraint: str) -> str:
    return (
        f"adds constraint {constraint} to country_country, which the "
        "serving release's writes may break; declare contract_of naming a "
        "migration of the release that already obeys it"
    )


CONSTRAINING = [
    pytest.param(
        migrations.AddConstraint("country", CHECK),
        _undeclared("country_phone_code_gte_1"),
        id="check",
    ),
    pytest.param(
        AddConstraintNotValid("country", CHECK),
        _undeclared("country_phone_code_gte_1"),
        id="check not valid",
    ),
    pytest.param(
        migrations.AddConstraint("country", UNIQUE),
        _undeclared("country_phone_code_once"),
        id="unique",
    ),
    pytest.param(
        AddUniqueConstraintAdaptively("Country", UNIQUE),
        _undeclared("country_phone_code_once"),
        id="unique built concurrently",
    ),
    pytest.param(
        migrations.AlterUniqueTogether(
            "country", {("phone_code", "sort_order")}
        ),
        _undeclared("unique (phone_code, sort_order)"),
        id="unique together",
    ),
    pytest.param(
        migrations.AlterField(
            "country",
            "phone_code",
            models.PositiveIntegerField(blank=True, null=True, unique=True),
        ),
        _undeclared("unique (phone_code)"),
        id="unique field",
    ),
    pytest.param(
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.AddConstraint("country", CHECK)]
        ),
        _undeclared("country_phone_code_gte_1"),
        id="check, database only",
    ),
    *(
        pytest.param(
            migrations.RunSQL(sql),
            (
                "RunSQL adds a constraint to country_country, which the "
                "serving release's writes may break; declare contract_of "
                "naming a migration of the release that already obeys it"
            ),
            id=sql,
        )
        for sql in (
            (
                "ALTER TABLE country_country ADD CONSTRAINT foo "
                "CHECK (phone_code > 0) NOT VALID"
            ),
            'ALTER TABLE ONLY public."country_country" ADD UNIQUE (phone_code)',
            (
                "ALTER TABLE country_country ADD COLUMN marker integer "
                "CHECK (phone_code < 100)"
            ),
            (
                "ALTER TABLE country_country ADD IF NOT EXISTS marker integer "
                "DEFAULT 0 UNIQUE"
            ),
            (
                "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS foo "
                "ON country_country (phone_code)"
            ),
        )
    ),
]


class TestAddingConstraints:
    """A constraint the serving release's writes break is an outage of them
    for the length of the rollout, ``NOT VALID`` or not (#1109)."""

    @pytest.mark.parametrize(("operation", "reason"), CONSTRAINING)
    def test_on_a_table_in_use_it_is_blocked(self, operation, reason):
        migration = _migration("country", "0999_constrain", [operation])

        findings = _classify(*_serving_now(), [migration])

        assert [f.reason for f in findings] == [reason]
        assert findings[0].blocking

    @pytest.mark.parametrize(("operation", "_reason"), CONSTRAINING)
    def test_after_the_release_that_obeys_it_it_is_safe(
        self, operation, _reason
    ):
        migration = _migration(
            "country", "0999_constrain", [operation], contract_of=[SERVED]
        )

        assert _classify(*_serving_now(), [migration]) == []

    @pytest.mark.parametrize(("operation", "_reason"), CONSTRAINING)
    def test_in_the_same_deploy_as_that_release_it_is_blocked(
        self, operation, _reason
    ):
        obeying = _migration("country", "0998_obeys", [])
        migration = _migration(
            "country",
            "0999_constrain",
            [operation],
            contract_of=[("country", "0998_obeys")],
        )

        findings = _classify(*_serving_now(), [obeying, migration])

        assert [f.reason for f in findings] == [
            (
                "contract_of country.0998_obeys is pending in this same "
                "deploy; deploy the release that contains it first"
            )
        ]

    def test_on_a_table_the_same_deploy_creates_it_is_safe(self):
        created = _migration(
            "country",
            "0999_create",
            [
                migrations.CreateModel(
                    "Brand",
                    [
                        ("id", models.BigAutoField(primary_key=True)),
                        ("code", models.IntegerField()),
                    ],
                ),
                migrations.AddConstraint(
                    "brand",
                    models.UniqueConstraint(
                        fields=["code"], name="brand_code_once"
                    ),
                ),
                migrations.AlterUniqueTogether("brand", {("id", "code")}),
                migrations.RunSQL(
                    "CREATE UNIQUE INDEX foo ON country_brand (code)"
                ),
            ],
        )

        assert _classify(*_serving_now(), [created]) == []

    def test_in_a_schema_the_router_keeps_the_app_out_of_it_is_ignored(self):
        migration = _migration(
            "country",
            "0999_constrain",
            [migrations.AddConstraint("country", CHECK)],
        )

        findings = _classify(
            *_serving_now(),
            [migration],
            allow=lambda app_label, **hints: app_label != "country",
        )

        assert findings == []

    def test_what_forbids_nothing_new_needs_no_declaration(self):
        state, applied = _serving_now()
        for operation in (
            migrations.AddConstraint("country", CHECK),
            migrations.AlterUniqueTogether(
                "country", {("phone_code", "sort_order")}
            ),
            migrations.AlterField(
                "country", "sort_order", models.IntegerField(unique=True)
            ),
        ):
            operation.state_forwards("country", state)
        relax = _migration(
            "country",
            "0999_relax",
            [
                migrations.RemoveConstraint(
                    "country", "country_phone_code_gte_1"
                ),
                migrations.AlterUniqueTogether("country", set()),
                migrations.AlterField(
                    "country",
                    "sort_order",
                    models.BigIntegerField(unique=True),
                ),
                migrations.RunSQL(
                    "CREATE INDEX foo ON country_country (phone_code)"
                ),
            ],
        )

        assert _classify(state, applied, [relax]) == []


class TestRenamesAndDeletes:
    def test_a_state_only_rename_that_keeps_the_column_is_safe(self):
        rename = _migration(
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

        assert _classify(*_serving_now(), [rename]) == []

    def test_a_real_rename_is_blocked(self):
        findings = _classify(
            *_serving_now(),
            [
                _migration(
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
        findings = _classify(
            *_serving_now(),
            [
                _migration(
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
        findings = _classify(
            *_serving_now(),
            [
                _migration(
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
        findings = _classify(
            *_serving_now(),
            [
                _migration(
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

    findings = _classify(
        ProjectState(real_apps=loader.unmigrated_apps),
        frozenset(),
        [graph.nodes[key] for key in order],
    )

    assert findings == []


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
